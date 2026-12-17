# Live Notes Continuous Background Processing Plan

> **For the implementing engineer:** Implement this plan task-by-task. Each task has a failing test first, a minimal implementation, a verification command, and a commit. Do not batch tasks.

**Goal:** When `MEM_LIVE_BACKGROUND_SUMMARIZE=1`, stored ASR segments are continuously folded into the live note by background LLM jobs while recording continues, note updates are pushed to the browser over SSE, and consecutive updates reuse Ollama's KV cache through a bounded continuation conversation.

**Architecture:** The WebSocket segment writer notifies a per-transcription continuous scheduler after every successfully stored segment. The scheduler coalesces notifications with a fixed debounce and calls the existing `start_note_job(..., "unconsumed")` path; if a job is already running, it leaves the transcription dirty and starts the next pass when the job ends. Each note commit publishes a new `live_note_updated` SSE event carrying the note snapshot. The job keeps an in-memory per-transcription conversation (`system + prior user prompts + canonical assistant note JSON`), passes it as `history_seed` to `get_llm_response`, and invalidates it when the graph's note/scope changes or when the context budget would overflow.

**Tech stack:** Python 3.11+ asyncio, stdlib-only `live_notes.py`, FastAPI/Neo4j-backed `live_manager.py`, vanilla JS/SSE in `dashboard.html`, unittest suites run from `mem-mcp/`.

## Scope and non-goals

- Continuous auto-processing is enabled only when `MEM_LIVE_BACKGROUND_SUMMARIZE=1`. Default audio-first mode remains pause/manual-triggered and unchanged.
- Existing manual **Update now** and **Rebuild note** paths remain; a continuous job and a manual request coalesce through the existing active-job check.
- No new streaming Ollama API: Ollama still returns one completed chat response per call. "Continuous" means successive background updates over SSE, not token streaming.
- No database schema change. History is in memory only, like the job registry; a restart safely loses it because the graph remains authoritative.
- Raw transcript segments stay Neo4j-only and are never embedded.

## Data flow

```text
ASR transcript frame
  -> gui.live_stream.asr_reader forwards and queues
  -> writer_loop stores segment with mem.db_append_segment
  -> writer_loop awaits mem.notify_live_segments_stored(transcription_id, user_id)
       if MEM_LIVE_BACKGROUND_SUMMARIZE=0: no-op
       else: mark dirty; schedule one debounce task per transcription
  -> debounce fires; if no active job, start_note_job(..., "unconsumed")
  -> _refresh_note processes all currently unconsumed windows sequentially
       history_seed = valid cached continuation history, if any
       LLM answer -> validate -> commit -> update history cache
       commit publishes memory_changed + live_note_updated
  -> dashboard SSE listener onLiveNoteUpdated replaces liveDetail.note and re-renders
  -> _run_note_job finally: if dirty, schedule the next pass
```

## Exact files and interfaces

| File | Change |
|---|---|
| `mem-mcp/src/mem_mcp/api/live_notes.py` | Add `LIVE_CONTINUOUS_DEBOUNCE_MS`; add pure helpers `assistant_note_turn(result)`, `live_history_chars(messages)`; extend `live_output_budget(..., history_chars=0)`; update `LIVE_SYSTEM_PROMPT` to state that prior turns are earlier revisions and the newest `EXISTING NOTE` is authoritative. |
| `mem-mcp/src/mem_mcp/api/live_manager.py` | Add per-transcription continuation cache (`_NOTE_HISTORY`, `_history_messages_for_job`, `_remember_note_history`, `clear_note_history`, `_note_fingerprint`); extend `_call_live_llm(..., history_seed=None, label="")`; update `_turns` to replace the newest user message on `refresh_prompt`; use history in `_refresh_note` with context-overflow reset; add continuous scheduler (`notify_live_segments_stored`, `_continuous_after_debounce`, `_kick_continuous_job`, `_schedule_continuous_if_dirty`); add `_note_update_payload` and publish `live_note_updated` from `_commit_note_window`; call scheduler resume in `_run_note_job` finally; clear history on transcription delete. |
| `mem-mcp/src/mem_mcp/api/gui.py` | In `live_stream`'s `writer_loop`, after a successful segment store call `await mem.notify_live_segments_stored(transcription_id, user_id)`; SSE event bus already forwards arbitrary event types from `publish_db_event`. |
| `mem-mcp/templates/dashboard.html` | Register `live_note_updated` in `initSSE`; add `onLiveNoteUpdated(data)` that ignores other transcriptions and replaces `liveDetail.note` plus title/refs, then re-renders note and session row. |
| `mem-mcp/tests/test_live_notes.py` | Add pure-helper tests, lifted-function history tests, scheduler tests, SSE payload tests, source call-site pins, and node-driven dashboard tests. Update test fakes' `get_llm_response` signatures to accept `label`. |
| `.env.example` | Document `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS=1500` next to `MEM_LIVE_BACKGROUND_SUMMARIZE`. |
| `docker-compose.yml` | Forward `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS=${MEM_LIVE_CONTINUOUS_DEBOUNCE_MS:-1500}` in the `mem-mcp` environment block. |
| `docs/critical-config.md` | Add the new live-notes knob. |
| `docs/live-notes.md` | Extend background mode, SSE event list, KV-cache continuation contract, invalidation/reset rules, and files/tests sections. |
| `AGENTS.md` | Extend the lean Live Notes hard-rule sentence to name continuous processing, SSE note snapshots, and KV continuation reuse. |
| `README.md` | Brief update to the Live Notes feature bullet. |

---

## Task 1: Pure continuation helpers and debounce knob

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py`
- Test: `mem-mcp/tests/test_live_notes.py`
- Config/docs: `.env.example`, `docker-compose.yml`, `docs/critical-config.md`

**Interfaces:**
```python
LIVE_CONTINUOUS_DEBOUNCE_MS = max(
    0, int(os.getenv("MEM_LIVE_CONTINUOUS_DEBOUNCE_MS") or 1500)
)

def assistant_note_turn(result) -> dict:
    """Canonical assistant message for continuation history.

    Always returns {"role": "assistant", "content": <JSON string>} with
    exactly title, text, referencedFactIds in stable key order. It must never
    include tool calls or unvalidated extra keys.
    """

def live_history_chars(messages) -> int:
    """Conservative character count of a continuation message list.

    Sums message content strings and any serialised tool_calls. Missing or
    non-list input returns 0. Used with live_output_budget so history cannot
    silently push the prompt past the context window.
    """

def live_output_budget(prompt_chars, context_tokens=None, min_predict=None,
                       history_chars=0) -> dict:
    """Existing contract, plus history_chars added to estimated prompt tokens."""
```

`LIVE_SYSTEM_PROMPT` gains this exact paragraph (keeping all existing pinned sentences):
```text
Earlier user and assistant turns in this conversation are previous revisions
of the same live note. The EXISTING NOTE block in the newest user message is
authoritative: update it from the newest transcript, and do not restore a
paragraph or reference that the newest note no longer contains.
```

**Step 1: Write the failing tests**

Add `LiveContinuationTests` to `mem-mcp/tests/test_live_notes.py`:

1. `test_assistant_note_turn_is_canonical_json`:
   - Input `{"title": "T", "text": "## A\n\nBody", "referencedFactIds": ["f2", "f1"], "extra": "drop"}`.
   - Assert role is `assistant`, `json.loads(content)` equals `{"title": "T", "text": "## A\n\nBody", "referencedFactIds": ["f2", "f1"]}`, and extra key is absent.
   - Assert output does not contain tool-call keys.
2. `test_live_history_chars_counts_content_and_tool_calls`:
   - Empty/non-list -> 0.
   - `[{"role":"user","content":"abcd"}, {"role":"assistant","content":"ef"}]` -> 6.
   - Tool calls list is counted as serialized JSON.
3. `test_live_output_budget_counts_history`:
   - With `LIVE_CONTEXT_TOKENS=1000`, `LIVE_MIN_NUM_PREDICT=100`, `history_chars=0` gives `ok=True`; with `history_chars=3000` gives `ok=False` and `budget == 0`.
4. `test_system_prompt_makes_newest_note_authoritative`:
   - Assert the new sentence fragments `"previous revisions"`, `"EXISTING NOTE block in the newest user message is"`, and `"authoritative"` are in `LIVE_SYSTEM_PROMPT`.
5. `test_continuous_debounce_knob_is_exported`:
   - Assert `hasattr(ln, "LIVE_CONTINUOUS_DEBOUNCE_MS")` and it is an int `>= 0`.
6. Source/config test in `BackgroundSummarizeTests` or a small `ContinuousConfigTests`:
   - Read `.env.example` and `docker-compose.yml` and assert `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` is documented and forwarded; `test_env_wiring` then enforces it automatically.

**Step 2: Run tests and confirm failure**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveContinuationTests tests.test_live_notes.BackgroundSummarizeTests
```

Expected: failures for missing helper/constant/prompt paragraph, and env wiring failure because the knob is not yet forwarded.

**Step 3: Implement**

In `live_notes.py`:
- Add `LIVE_CONTINUOUS_DEBOUNCE_MS` near the other `MEM_LIVE_*` tunables.
- Add `assistant_note_turn` using `json.dumps(..., ensure_ascii=False, separators=(",", ":"))` and fixed key insertion order `title`, `text`, `referencedFactIds`.
- Add `live_history_chars`: iterate only list/tuple messages; count `str(content)` for every message and `json.dumps(tool_calls, ensure_ascii=False, separators=(",", ":"))` when `tool_calls` is non-empty.
- Add `history_chars=0` to `live_output_budget` and compute `total_chars = max(0, int(prompt_chars)) + max(0, int(history_chars))`; keep all existing return keys and reason text readable (say `prompt + history` when history is non-zero, otherwise preserve the existing reason wording so existing tests stay exact).
- Add the system-prompt paragraph without removing any existing tested sentence.

In `.env.example`:
```dotenv
# Background mode only. A stored segment marks the transcription dirty and a
# single debounce task folds bursts into one background note update; a job
# already running finishes first and the next pass starts afterward. 0 starts
# immediately after the first stored segment. Requires MEM_LIVE_BACKGROUND_SUMMARIZE=1.
MEM_LIVE_CONTINUOUS_DEBOUNCE_MS=1500
```

In `docker-compose.yml` under the existing live-notes env block:
```yaml
- MEM_LIVE_CONTINUOUS_DEBOUNCE_MS=${MEM_LIVE_CONTINUOUS_DEBOUNCE_MS:-1500}
```

In `docs/critical-config.md`, add `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` (1500 ms, background-only coalescing) to the Live notes knob sentence.

**Step 4: Verify**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveContinuationTests tests.test_live_notes.BackgroundSummarizeTests tests.test_env_wiring
python3 -m py_compile src/mem_mcp/api/live_notes.py
```

**Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/tests/test_live_notes.py .env.example docker-compose.yml docs/critical-config.md
git commit -m "feat(live): add continuation prompt helpers and debounce knob"
```

---

## Task 2: `_call_live_llm` accepts a history seed and labels calls

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
```python
async def _call_live_llm(job: dict, prompt: str, system: str,
                         num_predict: int, parse=None, tools=None,
                         run_tool=None, refresh_prompt=None,
                         history_seed=None, label: str = ""):
```

Rules:
- For each attempt, build the message list fresh from the seed:
  - if `system`: `{"role": "system", "content": system}` first;
  - then a shallow copy of each message in `history_seed` (never mutate the caller's cached list or message dicts);
  - then `{"role": "user", "content": prompt}`.
- `history_seed` must not include a system message; it is the prior `user`/`assistant` turn list only.
- A retry starts from the same seed again, never from the failed attempt's tool turns.
- Pass `label=label` to `get_llm_response` only when `label` is non-empty (this keeps existing lifted fakes that do not accept `label` working unless they exercise the label path).
- Inside `_turns`, remember the index of the current user message (`len(history) - 1` after it is appended). On `refresh_prompt`, replace `history[current_user_index]`, not `history[1 if system else 0]`; with a seeded conversation, index 1 is an old turn and must never be overwritten.

**Step 1: Write the failing tests**

Add to `NoteCallRetryTests`:

1. Update both scripted `fake_llm` helpers to accept `label=""` and `**kwargs`, and record the `history` argument passed on each call.
2. `test_history_seed_is_prepended_after_system_before_new_prompt`:
   - Seed `[{"role":"user","content":"old prompt"}, {"role":"assistant","content":"old note"}]`.
   - Call `_call_live_llm` with prompt `"new prompt"`, system `"system"`, `history_seed=seed`.
   - Assert the `history` argument seen by the fake is exactly `[system, old user, old assistant, new user]`.
   - Assert the caller's seed list was not mutated.
3. `test_a_retry_rebuilds_from_the_same_seed_without_failed_tool_turns`:
   - Seed one user/assistant pair; first reply is a tool call, then a failing parse/empty answer that triggers retry, then a good answer.
   - Assert the final attempt's history again starts from `[system, seed..., new user]` and contains no assistant tool turn from the failed attempt.
4. `test_a_tool_refresh_replaces_the_newest_user_message_in_seeded_history`:
   - Seed two turns; reply with one tool turn and then final answer; capture histories.
   - Assert the refreshed prompt replaced the last message (the new prompt), while the earlier seeded user message is byte-identical to the seed.
5. `test_label_is_forwarded_only_when_present`:
   - Fake records `label`; call with `label="live_note t1 w1/1"` and assert received; call with default and assert the kwarg was not supplied (use a fake without label param for the second call, as existing tests do).

**Step 2: Run tests and confirm failure**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.NoteCallRetryTests
```

Expected: new tests fail (unexpected `history_seed`/`label` handling or wrong message index), existing retry tests still pass except where fake signatures need the documented update.

**Step 3: Implement**

Refactor only the history construction and `_turns` user index in `_call_live_llm`. Keep:
- `_unload_asr` behavior and `LIVE_BACKGROUND_SUMMARIZE` guard;
- cancellation registration and clearing;
- retry predicates and `LiveNoteTooLong` ordering;
- tool execution and `refresh_prompt` call timing;
- empty-answer and repeat-abort logging.

Do not pass `history_seed` to `_reformat_note` or `_compact_note`; their prompts are standalone repair calls.

**Step 4: Verify**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.NoteCallRetryTests tests.test_live_notes.RepeatAbortTests tests.test_live_notes.JobContractTests
python3 -m py_compile src/mem_mcp/api/live_manager.py
```

**Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): seed note calls with prior continuation history"
```

---

## Task 3: Continuation cache with invalidation and context reset

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces and cache shape**

In `mem-mcp/src/mem_mcp/api/live_manager.py`:

```python
_NOTE_HISTORY = {}
_HISTORY_LOCK = threading.Lock()

def _note_fingerprint(note, referenced_ids) -> str:
    """Stable digest of the committed graph note: title, text, sorted refs."""

def _history_messages_for_job(transcription_id: str, user_id: str,
                              transcription: dict, note, referenced_ids,
                              rebuilding: bool) -> list:
    """Return a copy of valid prior user/assistant turns, else [].

    Drops the cache when rebuilding, or when user, model, note id, scope
    (clientId/contextId and their resolved names), or note fingerprint differ.
    """

def _remember_note_history(transcription_id: str, user_id: str,
                           transcription: dict, note, referenced_ids,
                           messages: list) -> None:
    """Store the continuation messages and the fingerprint they committed."""

def clear_note_history(transcription_id: str) -> None:
    """Drop continuation cache for one transcription (delete/rebuild)."""
```

A cache entry stores:
```python
{
    "userId": user_id,
    "model": LIVE_MODEL,
    "noteId": (note or {}).get("id"),
    "scope": [clientId, contextId, clientName, contextName],
    "fingerprint": _note_fingerprint(note, referenced_ids),
    "messages": list(messages),
}
```

Use `hashlib.sha256` over a canonical JSON payload for `_note_fingerprint`; include `(note or {}).get("name") or ""`, `(note or {}).get("text") or ""`, and `sorted(str(id) for id in referenced_ids if id)`.

**`_refresh_note` changes**

At the start after loading `existing` and `referenced`:
```python
history = _history_messages_for_job(
    transcription_id, user_id, transcription, existing, referenced, rebuilding,
)
```
For each window:
1. Keep building `prompt = build_live_prompt(...)` exactly as today.
2. Compute budget against both current prompt, system prompt, and history:
   ```python
   budget = live_output_budget(
       len(prompt) + len(LIVE_SYSTEM_PROMPT),
       history_chars=live_history_chars(history),
   )
   ```
3. If `not budget["ok"]` and `history`:
   - log at INFO with transcription id and `live_history_chars(history)` that the conversation is being reset for context;
   - `history = []`;
   - `clear_note_history(transcription_id)`;
   - recompute budget with `history_chars=0`.
4. If still not ok, raise the existing `LiveNoteTooLong` with the same segment-count/estimate shape.
5. Pass `history_seed=history` and `label=f"live_note {transcription_id} w{window_index}/{len(windows)}"` to `_call_live_llm` (keep a 1-based `window_index`).
6. After the note commit and after `working`/`referenced` are updated, append exactly one canonical turn to the conversation:
   ```python
   history = list(history) + [
       {"role": "user", "content": prompt},
       assistant_note_turn(result),
   ]
   ```
   Then call `_remember_note_history` with `working` and the committed `result["referencedFactIds"]`.
7. On retry/failure before commit, do not append the failed turn; prior valid cached history remains.

On `rebuilding` (`mode=="all"`), `history` starts empty and `_history_messages_for_job` clears old cache; after a successful rebuild commit the cache is repopulated from the rebuilt conversation so subsequent continuous updates can reuse it.

Call `clear_note_history(transcription_id)` in `db_delete_transcription` before deleting graph rows and in `release_note_segments` when a note is deleted/released (so a deleted note cannot leave an in-memory conversation).

**Step 1: Write the failing tests**

Add `LiveContinuationCacheTests`:

1. Pure lifted tests for `_note_fingerprint`:
   - Same note/refs in different ref order -> same digest.
   - Changed title/text/ref set -> different digest.
   - `None` note vs empty note behaves deterministically.
2. Lift `_history_messages_for_job` / `_remember_note_history` / `clear_note_history` with fake module globals and drive:
   - Valid state returns a deep-enough copy; mutating returned list/message does not mutate cache.
   - Wrong user, wrong model, wrong noteId, changed scope (clientId/contextId/clientName/contextName), changed note title/text, changed referenced ids, or `rebuilding=True` all return `[]` and remove the stale entry.
   - `clear_note_history` removes only that transcription.
3. Source/behavior contract tests in `JobContractTests`:
   - `_refresh_note` calls `_history_messages_for_job` before the window loop.
   - `_refresh_note` passes `history_seed=history` to `_call_live_llm`.
   - `_refresh_note` passes a non-empty `label=` containing `live_note`.
   - `_refresh_note` checks `live_output_budget` with `history_chars=live_history_chars(history)` and clears/reset when history does not fit; the reset must happen before the `LiveNoteTooLong` raise.
   - `_refresh_note` calls `_remember_note_history` after `_commit_note_window` and passes `assistant_note_turn(result)` into the appended history.
   - `db_delete_transcription` and `release_note_segments` call `clear_note_history`.
4. One behavioral test with a lifted `_refresh_note` harness if practical: fake DB has one unconsumed segment, fake `_call_live_llm` asserts `history_seed == []` on first run and `history_seed` has 2 messages on the next job after a commit; a second case with a note edit between jobs asserts `history_seed == []`. If the full def is too entangled to lift cheaply, cover the same call-site ordering with the source contract tests above and keep the helper tests behavioral.

**Step 2: Run tests and confirm failure**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveContinuationCacheTests tests.test_live_notes.JobContractTests
```

**Step 3: Implement**

Implement cache helpers, `_refresh_note` history wiring, and cleanup calls. Add `import hashlib` and import `assistant_note_turn`/`live_history_chars` from `live_notes`. Keep all existing window sequencing, tool loop, structure repair, reference fallback, compaction, and commit order unchanged.

**Step 4: Verify**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveContinuationCacheTests tests.test_live_notes.JobContractTests tests.test_live_notes.NoteCallRetryTests tests.test_live_notes.NoteStructureRepairTests
python3 -m py_compile src/mem_mcp/api/live_manager.py
```

**Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): reuse kv-cache continuation history with reset guards"
```

---

## Task 4: Continuous scheduler triggered by stored segments

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Modify: `mem-mcp/src/mem_mcp/api/gui.py`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces**

In `live_manager.py`:

```python
_CONTINUOUS = {}
_CONTINUOUS_LOCK = threading.Lock()
# per transcription: {"userId": str, "dirty": bool, "timer": asyncio.Task | None}

async def notify_live_segments_stored(transcription_id: str, user_id: str) -> bool:
    """Mark a transcription dirty and arm one debounce task.

    Returns False immediately when MEM_LIVE_BACKGROUND_SUMMARIZE is off.
    Otherwise schedules exactly one timer task per transcription while one is
    already pending, and returns True.
    """

async def _continuous_after_debounce(transcription_id: str, user_id: str) -> None:
    """Wait LIVE_CONTINUOUS_DEBOUNCE_MS, clear timer, kick one job if dirty."""

def _kick_continuous_job(transcription_id: str, user_id: str) -> None:
    """Start one unconsumed job if dirty and no job is active.

    If a queued/running job already exists, leave dirty=True so the job's
    finally hook schedules the next pass. Clear dirty only when a job is
    actually started; catch/log ValueError (no speech), LiveNoteTooLong, and
    unexpected errors so a bad segment cannot crash the writer loop.
    """

def _schedule_continuous_if_dirty(transcription_id: str, user_id: str) -> None:
    """Arm the debounce timer when dirty (called from _run_note_job finally)."""
```

Rules:
- `notify_live_segments_stored` must be called on the event-loop thread (writer_loop awaits it) and must not block on graph/LLM work: it only touches `_CONTINUOUS` and creates a timer task.
- `_kick_continuous_job` checks `_NOTE_JOBS` under `_JOB_LOCK` for same-user status in `("queued", "running")`; if active, return without clearing dirty.
- When starting, call `start_note_job(transcription_id, user_id, "unconsumed")` with no new mode.
- In `_run_note_job`'s `finally`, after `job["task"] = None` and the `_NOTE_JOBS` update, call `_schedule_continuous_if_dirty(transcription_id, user_id)`.
- On successful `db_append_segment` in `live_stream`'s `writer_loop`, call `await mem.notify_live_segments_stored(transcription_id, user_id)`. Use `try/except/else`: only the `else` branch notifies; a failed DB write does not trigger an update.
- Default mode guard is inside the scheduler; no extra gate check in `writer_loop`.

**Step 1: Write the failing tests**

Add `ContinuousSchedulerTests`:

1. `test_default_mode_notification_is_a_noop`:
   - `LIVE_BACKGROUND_SUMMARIZE=False`, call awaited notify; returns False; `_CONTINUOUS` has no dirty entry; no task created.
2. `test_notifications_coalesce_into_one_debounce_and_one_job`:
   - Background true, fake `LIVE_CONTINUOUS_DEBOUNCE_MS=0` or tiny; call notify three times before yielding; await sleep; assert fake `start_note_job` called exactly once with `("t1", "alice", "unconsumed")` and dirty cleared.
3. `test_a_firing_timer_does_not_start_while_a_job_is_active`:
   - Seed `_NOTE_JOBS["t1"]` running; notify + wait; assert no new start and dirty remains True.
   - Remove/terminate active job and call `_schedule_continuous_if_dirty`; wait; assert one start.
4. `test_a_job_finishing_resumes_dirty_work`:
   - Lift/prepare `_run_note_job` final path with fake `_refresh_note`/status; mark dirty during job; assert finally invokes scheduler and eventually one follow-up start. Pin the `_run_note_job` finally call site by AST/source if a full async job lift is too heavy.
5. `test_start_errors_are_logged_not_raised`:
   - Fake `start_note_job` raises `ValueError`, `LiveNoteTooLong`, and generic `RuntimeError`; assert `_kick_continuous_job` does not raise, logs a warning, and leaves dirty false so the next stored segment can retry.
6. `test_writer_loop_notifies_only_after_a_successful_store`:
   - Add to `AsrProxyTests` source test: in the `writer_loop` segment, `notify_live_segments_stored` appears in the success `else` branch after `mem.db_append_segment`, not in the `except` branch. Also assert the call is awaited.

**Step 2: Run tests and confirm failure**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.ContinuousSchedulerTests tests.test_live_notes.AsrProxyTests tests.test_live_notes.JobContractTests
```

**Step 3: Implement**

Add scheduler globals/functions to `live_manager.py`, wire `writer_loop` and `_run_note_job` finally. Keep scheduler state isolated from `_NOTE_LOCKS_GUARD`; use `_CONTINUOUS_LOCK` for continuous state so no existing lock is held while scheduling tasks.

**Step 4: Verify**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.ContinuousSchedulerTests tests.test_live_notes.AsrProxyTests tests.test_live_notes.BackgroundSummarizeTests tests.test_live_notes.JobContractTests
python3 -m py_compile src/mem_mcp/api/live_manager.py src/mem_mcp/api/gui.py
```

**Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/src/mem_mcp/api/gui.py mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): continuously schedule note updates from stored segments"
```

---

## Task 5: Push note snapshots over SSE and update the dashboard in place

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Modify: `mem-mcp/templates/dashboard.html`
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces**

In `live_manager.py`:
```python
def _note_update_payload(transcription_id: str, note_id: str, note: dict,
                         references: list, segment_ids: list) -> dict:
    return {
        "transcriptionId": transcription_id,
        "note": {
            "id": note_id,
            "name": note.get("title") or note.get("name") or "Live notes",
            "text": note.get("text") or "",
            "references": list(references or []),
        },
        "segmentIds": [str(sid) for sid in (segment_ids or [])],
    }
```

In `_commit_note_window`, after the note write, reference replacement, and consumption markers:
- fetch `references = db_get_note_references(writable_id, user_id)`;
- publish `await publish_db_event(user_id, "live_note_updated", _note_update_payload(...))` inside its own `try/except` so an SSE failure cannot fail a committed note (log WARNING);
- publish after `memory_changed` or immediately after it, and never before `db_mark_segments_consumed`.

In `dashboard.html`:
- In `initSSE`, register:
  ```js
  eventSource.addEventListener('live_note_updated', (e) => {
    try { onLiveNoteUpdated(JSON.parse(e.data)); }
    catch (err) { console.warn('[SSE] bad live_note_updated payload', err); }
  });
  ```
- Add `onLiveNoteUpdated(data)`:
  - return if `!data || !data.transcriptionId`;
  - ignore if `data.transcriptionId !== activeLiveTranscriptionId`;
  - return if `!liveDetail || !liveDetail.transcription`;
  - set `liveDetail.note = data.note` (preserve `references`);
  - update `liveDetail.transcription.noteId = data.note.id` and `noteTitle = data.note.name`;
  - call `renderLiveNote(); renderLiveSessions();`.
- Do not add any `/status` polling; `live_note_job` still drives job banner and terminal detail refresh.

**Step 1: Write the failing tests**

1. `LiveJobEventTests` / new `LiveNoteUpdateEventTests`:
   - Call `_note_update_payload` (lifted) and assert exact fields: transcription id, note id/name/text/references copy, segment ids stringified, no metadata leak.
   - Source/call-site pin in `_commit_note_window`: `db_mark_segments_consumed` and `db_set_note_references` occur before `live_note_updated`; the event name and payload helper call are present; publication is in a guarded `try/except`.
   - Behavioral lift of `_commit_note_window` with fake DB/fact functions and a recording `publish_db_event`: assert both `memory_changed` and `live_note_updated` are published, with note text/references from the commit. (If lifting the full async function is brittle, at minimum drive a focused helper and pin the call site by source, as existing `LiveJobEventTests` does.)
2. `LivePanelPushTests`:
   - `test_the_panel_subscribes_to_live_note_updates`: `_body("initSSE")` contains `'live_note_updated'`.
   - Node harness test `test_a_note_update_event_replaces_the_visible_note`: set `activeLiveTranscriptionId='t1'`, `liveDetail={transcription:{id:'t1'}, note:null}`, call `onLiveNoteUpdated({transcriptionId:'t1', note:{id:'n1', name:'Kickoff', text:'## A\\n\\nBody', references:[{id:'f1', name:'Fact'}]}})`, assert `liveDetail.note.id/name/text/references` updated and no throw.
   - Node harness test `test_a_note_update_for_another_transcription_is_ignored`: active `t1`, event `t2`; assert `liveDetail.note` unchanged.
   - `test_note_updates_do_not_reintroduce_status_polling`: existing no `/status` regex still passes.

**Step 2: Run tests and confirm failure**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveNoteUpdateEventTests tests.test_live_notes.LivePanelPushTests tests.test_live_notes.LiveJobEventTests
```

**Step 3: Implement**

Implement payload helper, commit publication, SSE listener, and handler. Keep note update payload small (note text is the committed text; titles-only references as the detail endpoint returns).

**Step 4: Verify**

```bash
cd mem-mcp
python3 -m unittest -v tests.test_live_notes.LiveNoteUpdateEventTests tests.test_live_notes.LivePanelPushTests tests.test_live_notes.LiveJobEventTests tests.test_live_notes.LiveGateRaceTests
python3 -m py_compile src/mem_mcp/api/live_manager.py
```

Also verify the dashboard script parses under the node harness (the live test class does this).

**Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/templates/dashboard.html mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): push note snapshots over SSE for continuous updates"
```

---

## Task 6: Documentation, contracts, and full regression pass

**Files:**
- Modify: `docs/live-notes.md`
- Modify: `AGENTS.md`
- Modify: `README.md`
- Modify: `docs/focused-tests.md` only if the live-suite account needs the new test class names
- Optionally update `task_history.md` only if the work is being closed as a tracked task (not required for this plan file's implementation unless the user asks).

**Documentation content**

In `docs/live-notes.md`:
- Under **Background mode**, add explicit bullets:
  - Stored segments trigger continuous background updates through `notify_live_segments_stored`, coalesced by `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` (default 1500 ms); a running job leaves the transcription dirty and the next pass starts after it finishes; default mode never schedules continuous jobs.
  - The pause/manual paths still work and coalesce with an active continuous job through `start_note_job`.
  - Every successful commit publishes `live_note_updated` with the committed note snapshot (id, title, text, title-only references) and consumed segment ids; the dashboard replaces the visible note in place, while `live_note_job`/terminal detail refresh still syncs the full transcript.
  - KV-cache continuation: in-memory per-transcription conversation of system + prior user prompts + canonical assistant note JSON; next prompt is appended so Ollama reuses the longest common prefix; `_call_live_llm` retries rebuild from the same seed, not failed tool turns; lookup tool messages are not retained in the canonical history.
  - Invalidation rules: cache drops on note fingerprint change (title/text/reference ids), note id, scope, model, user change, rebuild, note deletion/transcription deletion, or context-budget overflow; overflow resets to a fresh full prompt and logs at INFO. Restart loses history safely. Label `live_note <id> wN/M` supplies the Ollama `prompt_eval_count` receipt.
- Update **The panel is pushed to** event list with `live_note_updated`, including ordering after consumption markers and guarded publish.
- Update **The prompt is four blocks** / tool section with the system-prompt authority paragraph and newest-user-message refresh rule.
- Update **Status, rebuilds and restarts** to mention continuous jobs and SSE note updates.
- Update **Files and tests** with new test classes and commands.

In `AGENTS.md`, extend the Live Notes hard-rule paragraph with: continuous background mode folds stored segments into the note (debounced, coalesced, SSE `live_note_updated`), and continuation history is bounded/invalidated with the newest `EXISTING NOTE` authoritative.

In `README.md`, update the Live Notes bullet to say background mode also updates continuously as segments arrive and pushes note snapshots over SSE.

**Step 1: Write/update documentation tests if needed**

- If any docs contract tests assert exact live-notes strings, update tests together with docs.
- Add no new source changes in this task.

**Step 2: Run the full focused suite**

```bash
cd mem-mcp
python3 -m unittest -v \
  tests.test_live_notes \
  tests.test_env_wiring \
  tests.test_docs_trees \
  tests.test_llm_reliability \
  tests.test_status_monitor \
  tests.test_mobile_layout
```

Then run the full focused-suite command from `AGENTS.md` (all modules in `docs/focused-tests.md`) before claiming completion.

**Step 3: Verify syntax, whitespace, and template**

```bash
cd /data/opt/mem-mcp
python3 -m py_compile \
  mem-mcp/src/mem_mcp/api/live_notes.py \
  mem-mcp/src/mem_mcp/api/live_manager.py \
  mem-mcp/src/mem_mcp/api/gui.py
git -c core.whitespace=cr-at-eol diff --check
```

The node-backed `test_live_notes.py` live panel tests must pass (they serve as the template syntax/load check).

**Step 4: Commit**

```bash
git add docs/live-notes.md AGENTS.md README.md docs/focused-tests.md
git commit -m "docs(live): document continuous background notes and kv-cache reuse"
```

---

## Final verification checklist

- [ ] Default mode (`MEM_LIVE_BACKGROUND_SUMMARIZE=0`): segment write does not schedule jobs; pause/manual behavior is byte-for-byte unchanged; `test_live_notes` and `test_env_wiring` pass.
- [ ] Background mode: stored segment triggers one debounced `unconsumed` job; a running job is not duplicated; dirty work resumes after the job's finally hook.
- [ ] Every successful commit publishes `live_note_updated` after note/reference/consumption writes; dashboard updates the active note and ignores other transcriptions.
- [ ] Consecutive jobs pass prior user/assistant turns as `history_seed`; retries restart from the same seed; tool refresh replaces only the newest user message.
- [ ] Manual note edit, rebuild, scope change, note/transcription delete, model change, or context overflow invalidates/resets continuation history.
- [ ] `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` is in `.env.example`, forwarded in `docker-compose.yml`, documented in `docs/critical-config.md` and `docs/live-notes.md`, and `test_env_wiring` passes.
- [ ] No `/status` polling introduced; `live_note_job`, `live_gate_released`, `live_gate_state`, and `live_note_updated` all arrive through `/api/events`.
- [ ] All specified tests and the full focused suite pass, and each task has its own commit.
