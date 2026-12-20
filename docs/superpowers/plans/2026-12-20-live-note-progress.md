# Live-Note Progress Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The live-note job banner shows the current phase and the latest tool call (with a running count) for automatic updates and manual rebuilds, delivered over the existing `live_note_job` SSE event.

**Architecture:** A generic `on_tool` callback on `LLMCall` fires at the harness's single tool execution point. The live-note window calls pass a closure that writes `tool`/`toolCalls` onto the job dict and announces through the existing job publisher; `_job_public` carries both fields and the dashboard banner renders them.

**Tech Stack:** Python 3.11 stdlib in tests, FastAPI/vanilla JS dashboard (`mem-mcp/templates/dashboard.html`), SSE via `publish_db_event`.

**Spec:** `docs/superpowers/specs/2026-12-20-live-note-progress-design.md`

## Global Constraints

- No new SSE event type and no polling: the banner updates from existing `live_note_job` events only.
- `_run_tool_call` is the only tool execution point; `on_tool` fires once per executed call - including a tool that raises and the invalid-JSON path - and a callback that raises never changes the tool result or stops the round.
- Callback exceptions are logged and swallowed.
- The `tool` field clears when the job advances to the next window; `toolCalls` is cumulative for the job.
- Tests stay dependency-light: the harness in `tests/test_llm_harness.py`, live-manager helpers in `tests/test_live_transcript.py`, dashboard pinned as source text in `tests/test_briefing.py`.
- Every changed Python file passes `python3 -m py_compile`; `git -c core.whitespace=cr-at-eol diff --check` is clean; tests run from `mem-mcp/` as `python3 -m unittest tests.<module>`.
- Every new test is verified RED before its implementation and GREEN after.

## Decisions taken here (the design left them to the builder)

- Phase labels: `queued` Queued, `summarising` Updating the note, `compacting` Compacting, `formatting` Formatting, `committing` Saving, `done` Done, `deferred` Paused, `error` Failed; an unknown phase falls back to the raw phase string.
- Tool detail: `"<name> <compact JSON args>"`, args serialized with `separators=(",", ":")`, truncated at 80 characters with `…`; empty args render the name alone.
- The template-selection pass reports its `load_note_template` call like any other tool call.
- `toolCalls` counts every reported call for the job (cumulative); only `tool` clears per window.

## Review Focus

1. **A callback that raises** - must not change the tool result or stop the round (Task 1 test).
2. **Invalid JSON arguments** - the call was attempted, so it still notifies, and the round continues (Task 1).
3. **Jobs with no callback** - brief jobs and any other `LLMCall` caller pass no `on_tool`; behaviour must be byte-identical (Task 1).
4. **Stale tool in the banner** - the previous window's tool must not survive the advance to the next window (Task 2).
5. **Rapid tool calls** - the last call wins and the count is right; the payload stays bounded (Task 2).

---

### Task 1: `on_tool` callback on the LLM harness

**Files:**
- Modify: `mem-mcp/src/mem_mcp/core/llm_harness.py`
- Test: `mem-mcp/tests/test_llm_harness.py`

**Interfaces:**
- Consumes: existing `LLMCall.__init__` keyword arguments and `_run_tool_call`.
- Produces: `LLMCall(..., on_tool=None)` where `on_tool(name: str, args: dict, result: str) -> None`; a private `_notify_tool(name, args, result)` that guards the callback; the callback fires beside every `_log_tool` call in `_run_tool_call` (normal path, failing-tool path, invalid-JSON path with `args={}`).

- [ ] **Step 1: Write the failing tests**

Follow the fake `run_tool` conventions already in `tests/test_llm_harness.py`.

```python
def test_the_tool_callback_sees_each_executed_call(self):
    seen = []
    call = self.make_call(tools=[...], run_tool=lambda name, args: "ok",
                          on_tool=lambda name, args, result: seen.append((name, args, result)))
    call.run()
    self.assertEqual(seen, [("lookup", {"q": "x"}, "ok")])

def test_the_tool_callback_sees_a_failing_tool(self):
    # run_tool raises; the round continues and the callback gets the "name failed: ..." string

def test_the_tool_callback_sees_invalid_json_arguments(self):
    # a tool call whose arguments are not JSON: callback fires with args == {}

def test_a_raising_callback_does_not_change_the_tool_result(self):
    # on_tool raises; the tool message content is still the tool's result and run() returns
```

- [ ] **Step 2: Run to verify RED**

Run: `python3 -m unittest tests.test_llm_harness -v`
Expected: `TypeError: __init__() got an unexpected keyword argument 'on_tool'`.

- [ ] **Step 3: Implement**

- Add `on_tool=None` as the last keyword argument of `LLMCall.__init__` and store it.
- Add:

```python
def _notify_tool(self, name, args, result):
    if not self.on_tool:
        return
    try:
        self.on_tool(name, args, result)
    except Exception as exc:  # progress reporting must never break a round
        logger.warning("tool progress callback failed for %s: %s", name, exc)
```

- In `_run_tool_call`, call `self._notify_tool(...)` immediately after each `_log_tool(...)` call: the normal/failing path with the parsed `args`, the invalid-JSON path with `{}`.

- [ ] **Step 4: Run to verify GREEN**

Run: `python3 -m unittest tests.test_llm_harness -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
python3 -m py_compile mem-mcp/src/mem_mcp/core/llm_harness.py
git -c core.whitespace=cr-at-eol diff --check
git add mem-mcp/src/mem_mcp/core/llm_harness.py mem-mcp/tests/test_llm_harness.py
git commit -m "feat(llm): notify a tool-progress callback from the harness"
```

---

### Task 2: Job payload and live-note wiring

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Test: `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: `LLMCall(..., on_tool=...)` from Task 1.
- Produces:
  - `_job_public(job)` includes `"tool": job.get("tool")` and `"toolCalls": job.get("toolCalls") or 0`.
  - A job dict seeds `"tool": None, "toolCalls": 0` beside the other fields.
  - `_note_tool_call(job, name, args, result)` - renders the compact detail, increments `toolCalls`, sets `tool`, and announces through the same publisher `_set_job` uses.
  - `_clear_tool_progress(job)` - sets `tool` back to `None`.
  - `_call_live_llm(..., on_tool=None)` passes `on_tool=on_tool` to every `LLMCall` it builds.

- [ ] **Step 1: Write the failing tests**

In `tests/test_live_transcript.py` (it already imports the live-manager modules and uses fakes):

```python
def test_the_job_payload_carries_the_latest_tool_and_count(self):
    payload = live_manager._job_public({"transcriptionId": "t1", "status": "running",
                                        "tool": "load_note_template {}", "toolCalls": 3})
    self.assertEqual(payload["tool"], "load_note_template {}")
    self.assertEqual(payload["toolCalls"], 3)

def test_the_job_payload_defaults_the_tool_fields(self):
    payload = live_manager._job_public({"transcriptionId": "t1", "status": "running"})
    self.assertIsNone(payload["tool"])
    self.assertEqual(payload["toolCalls"], 0)

def test_the_tool_callback_updates_the_job_and_announces(self):
    # patch the publisher; call _note_tool_call(job, "load_note_template", {}, "done")
    # assert job["tool"] == "load_note_template", job["toolCalls"] == 1, one event published

def test_advancing_to_the_next_window_clears_the_tool(self):
    # job["tool"] set; _clear_tool_progress(job); assert tool is None, toolCalls unchanged
```

- [ ] **Step 2: Run to verify RED**

Run: `python3 -m unittest tests.test_live_transcript -v`
Expected: `AttributeError: module ... has no attribute '_note_tool_call'`.

- [ ] **Step 3: Implement**

- In `_job_public`, add the two fields.
- Seed the job dict with `"tool": None, "toolCalls": 0`.
- Add:

```python
TOOL_ARGS_CHARS = 80

def _note_tool_call(job, name, args, result):
    try:
        rendered = json.dumps(args or {}, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        rendered = ""
    if len(rendered) > TOOL_ARGS_CHARS:
        rendered = rendered[:TOOL_ARGS_CHARS] + "…"
    job["tool"] = f"{name} {rendered}".strip()
    job["toolCalls"] = int(job.get("toolCalls") or 0) + 1
    # announce exactly like _set_job does (same publisher, no new event type)

def _clear_tool_progress(job):
    job["tool"] = None
```

- Thread the callback: `_call_live_llm` gains `on_tool=None` and passes it to each `LLMCall(...)` it builds. At the note-window call sites (the window loop and the template-selection pass) build `on_tool=lambda name, args, result: _note_tool_call(job, name, args, result)` and pass it down.
- In the window loop, call `_clear_tool_progress(job)` where the job advances to the next window (beside the `window`/`windows` update and its announce).

- [ ] **Step 4: Run to verify GREEN**

Run: `python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
python3 -m py_compile mem-mcp/src/mem_mcp/api/live_manager.py
git -c core.whitespace=cr-at-eol diff --check
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_transcript.py
git commit -m "feat(live): report the latest tool call in the note job payload"
```

---

### Task 3: Banner rendering, docs and full verification

**Files:**
- Modify: `mem-mcp/templates/dashboard.html`
- Modify: `docs/live-notes.md`
- Test: `mem-mcp/tests/test_briefing.py` (source pins)

**Interfaces:**
- Consumes: the `live_note_job` payload from Task 2 (`phase`, `tool`, `toolCalls`).
- Produces: `livePhaseLabel(phase)` and the extended `renderLiveJob` / `onLiveJobEvent`.

- [ ] **Step 1: Write the failing tests**

Source pins in `tests/test_briefing.py` using `_source` and the `_js_function_source` helper the suite already uses for the dashboard:

```python
def test_the_banner_labels_the_phase(self):
    # livePhaseLabel maps summarising -> "Updating the note", compacting -> "Compacting"

def test_the_banner_shows_the_latest_tool_call(self):
    body = _js_function_source(self.dashboard, "renderLiveJob")
    self.assertIn("liveJob.tool", body)
    self.assertIn("🔧", body)
    self.assertIn("liveJob.toolCalls", body)

def test_the_sse_handler_keeps_the_tool_fields(self):
    body = _js_function_source(self.dashboard, "onLiveJobEvent")
    self.assertIn("data.tool", body)
    self.assertIn("data.toolCalls", body)
```

- [ ] **Step 2: Run to verify RED**

Run: `python3 -m unittest tests.test_briefing -v`
Expected: the new pins fail (`livePhaseLabel` missing, no `liveJob.tool`).

- [ ] **Step 3: Implement**

- `const LIVE_PHASE_LABELS = {...}` and `function livePhaseLabel(phase) { return LIVE_PHASE_LABELS[phase] || phase || ''; }` beside `renderLiveJob`.
- `renderLiveJob`: line 1 becomes `⏳ ${livePhaseLabel(liveJob.phase) || 'Updating the note'} · window X/Y (N segments so far)…` (so the running phase `summarising` keeps the old text); append a second line `🔧 ${liveJob.tool}${liveJob.toolCalls > 1 ? ' · ' + liveJob.toolCalls + ' calls' : ''}` when `liveJob.tool` is set. Keep the paused/error branches.
- `onLiveJobEvent`: copy `phase`, `tool` and `toolCalls` from the payload into `liveJob`.
- `docs/live-notes.md`: correct the statement that rebuild windows carry no tools (the code passes tools on every window) and note that the banner shows the phase and the latest tool call with a count.

- [ ] **Step 4: Run the focused suites, then the full documented suite**

Run: `python3 -m unittest tests.test_briefing tests.test_live_transcript tests.test_live_notes tests.test_llm_harness tests.test_mobile_layout -v`
Then run the full 32-module command from `AGENTS.md` (Focused Tests), from `mem-mcp/`, with a generous timeout. Check the exit status first.
Expected: all OK.

- [ ] **Step 5: Commit**

```bash
git -c core.whitespace=cr-at-eol diff --check
git add mem-mcp/templates/dashboard.html docs/live-notes.md mem-mcp/tests/test_briefing.py
git commit -m "feat(live): show the note job phase and tool calls in the banner"
```
