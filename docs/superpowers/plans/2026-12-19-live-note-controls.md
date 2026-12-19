# Live Controls (Update now / Rebuild note / segment edits) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `Update now` regenerate the transcript from raw segments before updating the note, make every note update use the large model, and regenerate on raw-segment edits whenever no recording is active.

**Architecture:** `Update now` calls a new `POST .../regenerate` route that force-marks every raw segment dirty (`db_mark_all_segments_dirty`) and then reuses the existing reconstruct-then-note pipeline (`schedule_note_pipeline(..., "unconsumed")`). Note LLM call sites in `live_manager.py` pass `model=LARGE_MODEL, base_url=LARGE_LLM_URL`; reconstruction keeps `SMALL_MODEL`. The segment PATCH/DELETE routes schedule that same pipeline whenever the gate is free, not only when status is `paused`.

**Tech Stack:** Python 3 (FastAPI app module `gui.py`, dependency-light `live_manager.py`), vanilla JS in `templates/dashboard.html`, unittest suites that lift shipping functions with `ast` and drive the dashboard JS through node.

**Spec:** `docs/superpowers/specs/2026-12-19-live-note-controls-design.md`

## Global Constraints

- Audio priority is absolute: no regeneration or note work while `LIVE_GATE.is_recording(user_id)` is true.
- `schedule_note_pipeline` creates an asyncio task, so it is called on the event-loop thread, never inside `asyncio.to_thread`.
- Note updates (incremental, compaction, re-format, rebuild) use `MEM_LARGE_MODEL` / `MEM_LARGE_LLM_URL`; transcript reconstruction keeps `MEM_SMALL_MODEL` / `MEM_SMALL_LLM_URL`.
- Anything `gui.py` reads as `mem.<name>` is re-exported from `mem-mcp/src/mem_mcp/domain/memory.py` (the `FacadeExportTests` guard enforces this).
- Run focused tests from `mem-mcp/` as dotted modules (`python3 -m unittest tests.test_live_notes tests.test_live_transcript tests.test_env_wiring`); run `python3 -m py_compile` on every changed Python file; run `git -c core.whitespace=cr-at-eol diff --check` before each commit.
- Do not touch Docker or the databases directly; deploy is a git push.

## Review Focus

- Empty transcript: `Update now` on a transcription with no speech must answer `202` with a queued payload, not a 500 from the note stage.
- Double press: a second `Update now` while the pipeline runs must merge into `pendingMode`, not start two pipelines, and the dirty marks must happen before scheduling so a running pipeline cannot read stale blocks.
- Recording starts between click and pipeline: the pipeline's existing abort path must still win (regenerate must not bypass the gate).
- Nothing invalidated: a segment edit whose invalidation reports no dirty blocks must schedule nothing.
- While recording a segment edit must keep today's branch exactly: background notify only when `MEM_LIVE_BACKGROUND_SUMMARIZE` is on.

---

### Task 1: `Update now` regenerates the transcript

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Modify: `mem-mcp/src/mem_mcp/domain/memory.py`
- Modify: `mem-mcp/src/mem_mcp/api/gui.py`
- Modify: `mem-mcp/templates/dashboard.html`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
- Consumes: `db_get_transcription(transcription_id, user_id) -> Optional[dict]` (live_manager.py:327), `LIVE_GATE.is_recording(user_id) -> bool`, `schedule_note_pipeline(transcription_id, user_id, mode="unconsumed") -> None` (live_manager.py:2975), `RecordingError`-style `RecordingActiveError` from `live_notes.py`, `_FakeDriver`/`_FakeResult`/`_lift_manager_function` and `gui_functions` from the test module itself.
- Produces: `db_mark_all_segments_dirty(transcription_id: str, user_id: str) -> int`; `regenerate_transcript(transcription_id: str, user_id: str) -> Optional[dict]`; route `POST /api/live/transcriptions/{transcription_id}/regenerate` returning `202 {"job": <queued payload>}`; dashboard `async function regenerateLiveTranscript()`.

- [ ] **Step 1: Write the failing tests**

Add to `mem-mcp/tests/test_live_notes.py`:

```python
class TranscriptRegenerationTests(unittest.TestCase):
    """Update now is a redo of the transcript, not a note-only pass."""

    def test_mark_all_segments_dirty_resets_only_speech_segments(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(rows=[{"marked": 3}]))
        mark = _lift_manager_function(
            "db_mark_all_segments_dirty", _require_driver=lambda: driver)
        self.assertEqual(mark("tr-1", "alice"), 3)
        query, params = driver.sessions[0].queries[0]
        self.assertIn("SET seg.reconstructedRevision = 0", query)
        self.assertIn("trim(coalesce(seg.text, '')) <> ''", query)
        self.assertIn("TranscriptionSegment {userId: $userId}", query)
        self.assertEqual(params, {"id": "tr-1", "userId": "alice"})

    def test_regenerate_marks_every_segment_then_runs_the_pipeline(self):
        calls = []
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            db_get_transcription=lambda tid, uid: {"id": tid, "noteId": "note-1"},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=(
                lambda tid, uid: calls.append(("mark", tid, uid)) or 7),
            schedule_note_pipeline=(
                lambda tid, uid, mode: calls.append(("schedule", tid, uid, mode))),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        job = regenerate("tr-1", "alice")
        # Order matters: a pipeline scheduled before the marks could read the
        # old blocks in the same pass.
        self.assertEqual(calls, [("mark", "tr-1", "alice"),
                                 ("schedule", "tr-1", "alice", "unconsumed")])
        self.assertEqual(job["transcriptionId"], "tr-1")
        self.assertEqual(job["mode"], "unconsumed")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["noteId"], "note-1")
        self.assertEqual(job["markedSegments"], 7)
        self.assertFalse(job["recording"])

    def test_regenerate_with_no_speech_still_queues(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            db_get_transcription=lambda tid, uid: {"id": tid},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda tid, uid: 0,
            schedule_note_pipeline=lambda *a: None,
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        job = regenerate("tr-1", "alice")
        self.assertIsNotNone(job)
        self.assertEqual(job["markedSegments"], 0)

    def test_regenerate_refuses_while_recording(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            db_get_transcription=lambda tid, uid: {"id": tid},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: True),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda *a: self.fail("marked while recording"),
            schedule_note_pipeline=lambda *a: self.fail("scheduled while recording"),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        with self.assertRaises(ln.RecordingActiveError):
            regenerate("tr-1", "alice")

    def test_regenerate_answers_none_for_an_unknown_transcription(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            db_get_transcription=lambda tid, uid: None,
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda *a: self.fail("marked an unknown transcription"),
            schedule_note_pipeline=lambda *a: self.fail("scheduled an unknown transcription"),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        self.assertIsNone(regenerate("tr-1", "alice"))

    def test_the_regenerate_route_hands_failures_to_the_shared_helpers(self):
        import ast
        import test_share_endpoints
        source = test_share_endpoints._read("mem-mcp/src/mem_mcp/api/gui.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "api_regenerate_live_transcription")
        body = ast.get_source_segment(source, node)
        self.assertIn("mem.regenerate_transcript(transcription_id, user_id)", body)
        self.assertIn("raise _conflict(exc)", body)
        self.assertIn("raise _service_unavailable(exc)", body)
        self.assertIn("status_code=404", body)
        self.assertNotIn("status_code=409", body,
                         msg="the conflict must go through _conflict so it is logged")
```

And in the dashboard-source class that already has `self._js` (the one built on `test_auth_guard._js_function_source`):

```python
    def test_update_now_regenerates_and_the_pause_fallback_only_summarises(self):
        regenerate = self._js("templates/dashboard.html", "regenerateLiveTranscript")
        self.assertIn("/regenerate", regenerate)
        for guard in ("liveGatePending", "liveRecording",
                      "liveTranscriptJobActive", "awaitLiveGate"):
            self.assertIn(guard, regenerate)
        self.assertIn("status === 409", regenerate)
        pause = self._js("templates/dashboard.html", "pauseLiveRecording")
        self.assertIn("await summarizeLive()", pause,
                      msg="the pause fallback means 'summarise the note', not 'redo the transcript'")
        import test_share_endpoints
        html = test_share_endpoints._read("mem-mcp/templates/dashboard.html")
        self.assertIn('onclick="regenerateLiveTranscript()"', html)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes.TranscriptRegenerationTests -v`
Expected: ERROR `live_manager.py has no top-level {'regenerate_transcript'}` and `gui.py has no top-level {'api_regenerate_live_transcription'}`; the dashboard test fails on the missing function.

- [ ] **Step 3: Implement the backend**

In `live_manager.py`, after `db_list_reconstructable_segments` (ends at line 1444):

```python
def db_mark_all_segments_dirty(transcription_id: str, user_id: str) -> int:
    """Reset every text-bearing raw segment to the dirty marker; return the count.

    This is the force step behind **Update now**: reconstruction skips clean
    segments, so a full redo means clearing their marker first.
    """
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE trim(coalesce(seg.text, '')) <> ''
            SET seg.reconstructedRevision = 0
            RETURN count(seg) AS marked
            """,
            id=transcription_id, userId=user_id,
        ).data()
    return int(rows[0]["marked"]) if rows else 0
```

In `live_manager.py`, after `schedule_pause_pipeline` (line 3010-3012):

```python
def regenerate_transcript(transcription_id: str, user_id: str) -> Optional[dict]:
    """Redo the transcript from every raw segment, then update the note.

    What **Update now** means: the reconstructed text is regenerated from raw
    evidence and the note is refreshed from the new blocks by the same
    reconstruct-then-note pipeline a pause runs. Returns a queued
    note-job-shaped payload, or None when the transcription is unknown.
    """
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        return None
    if LIVE_GATE.is_recording(user_id):
        raise RecordingActiveError(
            "Transcript regeneration runs when the recording is paused.")
    marked = db_mark_all_segments_dirty(transcription_id, user_id)
    logger.info("live transcript: regenerating %s from %s raw segment(s)",
                transcription_id, marked)
    schedule_note_pipeline(transcription_id, user_id, "unconsumed")
    return {
        "transcriptionId": transcription_id,
        "mode": "unconsumed",
        "status": "queued",
        "phase": "queued",
        "consumedSegments": 0,
        "changed": False,
        "error": None,
        "noteId": transcription.get("noteId"),
        "startedAt": None,
        "finishedAt": None,
        "recording": False,
        "markedSegments": marked,
    }
```

In `memory.py`'s `from live_manager import (...)` list (lines 56-82) add `regenerate_transcript` next to `schedule_pause_pipeline, schedule_note_pipeline`.

In `gui.py`, between `api_summarize_live_transcription` and `api_reprocess_live_transcription` (line 3757):

```python
@web_app.post("/api/live/transcriptions/{transcription_id}/regenerate",
              response_class=JSONResponse)
async def api_regenerate_live_transcription(request: Request,
                                            transcription_id: str):
    user_id = _require_user(request)
    try:
        # Marks and schedules on this thread: the pipeline task must be
        # created on the event loop, and the marks are a small graph write.
        job = mem.regenerate_transcript(transcription_id, user_id)
    except mem.RecordingActiveError as exc:
        raise _conflict(exc)
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    if job is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    return JSONResponse(status_code=202, content={"job": job})
```

- [ ] **Step 4: Implement the dashboard wiring**

In `dashboard.html`, change the button at line 1272:

```html
<button id="live-update-btn" class="btn btn-sm" onclick="regenerateLiveTranscript()">Update now</button>
```

Add after `summarizeLive()` (line 4833) a function mirroring its guards and 409 handling, with the new call and copy:

```js
  async function regenerateLiveTranscript() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveGatePending && !liveBackgroundSummarize) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveRecording) {
      toast('⚠️ Stop the recording first — audio has priority');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    if (!confirm('Regenerate the transcript from the raw segments? Manual transcript edits are replaced.')) return;
    const id = liveDetail.transcription.id;
    try {
      const data = await api.post('live/transcriptions/' + encodeURIComponent(id) + '/regenerate', {});
      liveJob = data.job || liveJob;
      renderLiveJob();
      renderLiveControls(liveDetail.transcription);
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Update now again');
        return;
      }
      if (e && e.status === 409) {
        toastApiError(e, 'Could not regenerate the transcript');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not regenerate the transcript');
    }
  }
```

Keep `summarizeLive()` unchanged: the pause button fallback (`pauseLiveRecording`) still calls it.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes tests.test_live_transcript -v`
Expected: PASS. Then `python3 -m py_compile src/mem_mcp/api/live_manager.py src/mem_mcp/api/gui.py src/mem_mcp/domain/memory.py`.

- [ ] **Step 6: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/src/mem_mcp/api/gui.py \
        mem-mcp/src/mem_mcp/domain/memory.py mem-mcp/templates/dashboard.html \
        mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): Update now regenerates the transcript before updating the note"
```

---

### Task 2: Every note update uses the large model

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
- Consumes: `_call_live_llm(job, prompt, system, num_predict, ..., model=None, base_url=None)` (live_manager.py:3735) and its `_turns` resolution `resolved_model = model or SMALL_MODEL` (line 3825).
- Produces: note call sites (`_compact_note`, `_reformat_note`, `_refresh_note`) pass `model=LARGE_MODEL, base_url=LARGE_LLM_URL`; `_call_live_llm` logs the resolved model name.

- [ ] **Step 1: Write the failing tests**

Add to the source-pinning class in `test_live_notes.py`:

```python
    def _live_llm_call_kwargs(self, function_name):
        import ast
        import test_share_endpoints
        source = test_share_endpoints._read("mem-mcp/src/mem_mcp/api/live_manager.py")
        tree = ast.parse(source)
        function = next(
            n for n in tree.body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == function_name)
        calls = [n for n in ast.walk(function)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)
                 and n.func.id == "_call_live_llm"]
        self.assertEqual(len(calls), 1, msg=f"{function_name} must make one note call")
        return {keyword.arg: keyword.value for keyword in calls[0].keywords}

    def test_every_note_update_uses_the_large_model(self):
        import ast
        for name in ("_compact_note", "_reformat_note", "_refresh_note"):
            with self.subTest(function=name):
                kwargs = self._live_llm_call_kwargs(name)
                self.assertIsInstance(kwargs.get("model"), ast.Name)
                self.assertEqual(kwargs["model"].id, "LARGE_MODEL")
                self.assertIsInstance(kwargs.get("base_url"), ast.Name)
                self.assertEqual(kwargs["base_url"].id, "LARGE_LLM_URL")
```

Add to `NoteCallRetryTests` (it already has `_lift(replies, warnings)` at line 4050 and a repeat-abort script):

```python
    def test_the_retry_log_names_the_model_that_was_actually_asked(self):
        warnings = []
        call = self._lift([<the repeat-abort reply and a good reply used by
                           test_a_repeat_abort_is_retried_with_different_sampling>],
                          warnings)
        asyncio.run(call(<the job fixture the existing tests use>, "prompt",
                         "system", 64, model="tiny-custom"))
        joined = " ".join(str(item) for item in warnings)
        self.assertIn("tiny-custom", joined,
                      msg="the log must name the model that answered")
        self.assertNotIn("granite3.3:2b", joined,
                         msg="the lifted namespace's LARGE_MODEL value must not be assumed")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes -k "large_model or actually_asked" -v`
Expected: FAIL - `_compact_note`/`_reformat_note`/`_refresh_note` have no `model` keyword; the warning contains `granite3.3:2b`.

- [ ] **Step 3: Implement**

At the three note call sites pass the large model explicitly:

- `_compact_note` (line 3950): add `model=LARGE_MODEL, base_url=LARGE_LLM_URL,` to the `_call_live_llm(...)`.
- `_reformat_note` (line 3981): same.
- `_refresh_note` (line 4453): same.

In `_call_live_llm`, after `last_error = None` (line 3857):

```python
    # What the messages below name: the model this call actually resolved to,
    # not the role the note pipeline is documented to use.
    label_model = model or SMALL_MODEL
```

Replace `{LARGE_MODEL}` with `{label_model}` in the four messages at lines 3894, 3902, 3919 and 3924. Leave the `MEM_LARGE_MODEL selects a different one` hint and all other wording alone. Reconstruction (lines 3410/3439) already passes `model=SMALL_MODEL, base_url=SMALL_LLM_URL` - do not change it.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes tests.test_env_wiring -v`
Expected: PASS, including the existing routing test in `test_env_wiring` that pins reconstruction to the small model.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py
git commit -m "fix(live): note updates use the large model and say which model was asked"
```

---

### Task 3: Segment edits regenerate whenever no recording is active

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/gui.py` (`api_update_live_segment` line 3647-3654, `api_delete_live_segment` line 3700-3710)
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
- Consumes: `mem.LIVE_GATE.is_recording(user_id)`, `mem.db_get_transcription(...)`, `mem.schedule_note_pipeline(...)`, `mem.notify_live_segments_stored(...)`, `gui_functions(names, namespace)`.
- Produces: both segment mutation routes schedule `("unconsumed")` whenever `dirty` and the gate is free, independent of the transcription status.

- [ ] **Step 1: Write the failing tests**

```python
class SegmentMutationRegenerationTests(unittest.TestCase):
    """Editing raw speech regenerates it even when the transcription is idle."""

    def _drive_update(self, status, recording, background=False, dirty=True):
        scheduled, notified = [], []

        async def notify(transcription_id, user_id):
            notified.append((transcription_id, user_id))

        mem = types.SimpleNamespace(
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: recording),
            LIVE_BACKGROUND_SUMMARIZE=background,
            db_get_transcription=lambda tid, uid: {"id": tid, "status": status},
            db_update_segment=lambda tid, sid, uid, text, speaker: {"id": sid, "text": text},
            db_invalidate_transcript_segments=lambda tid, uid, ids: (
                {"dirtySegmentIds": ids} if dirty else {}),
            schedule_note_pipeline=lambda tid, uid, mode: scheduled.append((tid, uid, mode)),
            notify_live_segments_stored=notify,
            transcript_job_active=lambda tid, uid: False,
        )
        namespace = {
            "asyncio": asyncio, "mem": mem,
            "_require_user": lambda request: "alice",
            "_live_control_conflict": lambda *a: False,
            "_live_owner_token": lambda request: "owner",
            "HTTPException": type("HTTPException", (Exception,), {}),
            "_conflict": lambda exc: exc,
        }
        gui_functions({"api_update_live_segment"}, namespace)
        body = types.SimpleNamespace(text="hello", speaker="Ana")
        asyncio.run(namespace["api_update_live_segment"](object(), "tr-1", "seg-1", body))
        return scheduled, notified

    def test_an_idle_transcription_still_regenerates(self):
        scheduled, notified = self._drive_update("idle", recording=False)
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])
        self.assertEqual(notified, [])

    def test_a_paused_transcription_regenerates_as_before(self):
        scheduled, _ = self._drive_update("paused", recording=False)
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])

    def test_recording_keeps_the_background_branch(self):
        scheduled, notified = self._drive_update("recording", recording=True,
                                                 background=False)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [])

    def test_recording_with_background_summarize_notifies(self):
        scheduled, notified = self._drive_update("recording", recording=True,
                                                 background=True)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [("tr-1", "alice")])

    def test_nothing_invalidated_schedules_nothing(self):
        scheduled, notified = self._drive_update("idle", recording=False, dirty=False)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [])
```

Delete mirrors the same branch; pin it with a source assertion in the same test module:

```python
    def test_the_delete_route_uses_the_same_condition(self):
        import ast
        import test_share_endpoints
        source = test_share_endpoints._read("mem-mcp/src/mem_mcp/api/gui.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "api_delete_live_segment")
        body = ast.get_source_segment(source, node)
        self.assertIn("if record and not mem.LIVE_GATE.is_recording(user_id):", body)
        self.assertNotIn('record.get("status") == "paused"', body)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes.SegmentMutationRegenerationTests -v`
Expected: `test_an_idle_transcription_still_regenerates` FAILS with `[] != [('tr-1', 'alice', 'unconsumed')]`; the delete source test fails on the `status == "paused"` condition.

- [ ] **Step 3: Implement**

In both routes replace

```python
        if record and record.get("status") == "paused" \
                and not mem.LIVE_GATE.is_recording(user_id):
```

with

```python
        # The gate, not the row's status, decides whether work may run: an
        # idle or stopped transcription has just as much dirty speech as a
        # paused one, and leaving it pending meant an edit did nothing until
        # the next pause.
        if record and not mem.LIVE_GATE.is_recording(user_id):
```

Leave the `elif getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False):` branch untouched.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes -v`
Expected: PASS. Then `python3 -m py_compile src/mem_mcp/api/gui.py`.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/gui.py mem-mcp/tests/test_live_notes.py
git commit -m "fix(live): regenerate edited raw segments whenever no recording is active"
```

---

### Task 4: Documentation and full verification

**Files:**
- Modify: `docs/live-notes.md`
- Modify: `docs/critical-config.md`

**Interfaces:**
- Consumes: the behaviour shipped by Tasks 1-3.
- Produces: no code.

- [ ] **Step 1: Update `docs/live-notes.md`**

- Route list near line 104: add `.../regenerate` to the manual actions.
- Before the **Rebuild note** bullet (line 1184) add:

```markdown
- **Update now** calls `POST .../regenerate`: it resets `reconstructedRevision`
  to 0 on every raw segment with text, then schedules the same
  reconstruct-then-note pipeline a pause uses (`schedule_note_pipeline(...,
  "unconsumed")`). The transcript is regenerated from raw evidence before the
  note is updated, so manual transcript edits are replaced (the confirmation
  says so). It refuses while the gate is held, and a second press merges into
  the running pipeline's pending pass.
```

- Append to the Rebuild bullet: "Every note LLM call - incremental, compaction,
  re-format and rebuild - uses `MEM_LARGE_MODEL` / `MEM_LARGE_LLM_URL`; transcript
  reconstruction stays on `MEM_SMALL_MODEL` / `MEM_SMALL_LLM_URL`."
- The segment-edit bullet at line 1191: replace "while paused" with "whenever no recording is active (any transcription status)", keeping the recording-branch sentence that follows.

- [ ] **Step 2: Update `docs/critical-config.md`**

In the live-notes knob list (line 63), after `MEM_LARGE_MODEL` (defaults to `MEM_TINY_MODEL`) add: " - the model for every note update; reconstruction uses `MEM_SMALL_MODEL`".

- [ ] **Step 3: Verify docs and the whole change**

Run:

```bash
git -c core.whitespace=cr-at-eol diff --check
cd mem-mcp && python3 -m unittest tests.test_live_notes tests.test_live_transcript tests.test_env_wiring tests.test_matching_regressions tests.test_embedding_reliability tests.test_chunking tests.test_cypher_safety tests.test_backup_compression tests.test_people_extraction tests.test_graph_scope tests.test_mobile_layout tests.test_llm_reliability tests.test_status_monitor tests.test_sessions tests.test_auth_guard tests.test_google_auth tests.test_registration tests.test_vault_migration tests.test_sharing tests.test_share_endpoints tests.test_sharing_readpaths tests.test_skill_catalogue tests.test_action_items tests.test_briefing tests.test_roster tests.test_model_bench tests.test_decision_log tests.test_timeline tests.test_deliverables tests.test_asr_corrections tests.test_docs_trees
```

Expected: `OK` (the documented suite; no failures).

- [ ] **Step 4: Commit**

```bash
git add docs/live-notes.md docs/critical-config.md
git commit -m "docs(live): Update now regenerates, note updates use the large model"
```
