# LLM Harness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One generic conversation harness - instantiated per LLM call - that owns the messages, honors and logs tool calls, keeps the request prefix invariable for KV-cache reuse, and stamps every LLM and tool log line with a per-conversation UUID.

**Architecture:** A new dependency-light module `core/llm_harness.py` with an `LLMCall` class wrapping the existing transport `get_llm_response` (which stays the single choke point). The class seeds a message list (system, continuation seed, user prompt), runs the tool loop by appending assistant tool-call turns and tool results - never rewriting an earlier message - and logs each tool round with its `conversation_id`. Live notes migrate first (the loop inside `_call_live_llm`), then one simple call site proves the generic path.

**Tech Stack:** Python 3.11/3.14, `unittest`, no third-party test deps, httpx transport already in `core/common.py`.

**Spec:** `docs/superpowers/specs/2026-12-20-llm-harness-design.md`

## Global Constraints

- The prefix is invariable: the harness never rewrites an earlier message. Refreshed state is appended as a new user message.
- A tool call the model made is honored or reported to the model - never silently dropped.
- One `conversation_id` per logical call, shared across retries (`reset()` keeps it; `run()` never regenerates it).
- No `core` → `api` imports: live-note exception types reach the harness through `raise_tool_errors`.
- `get_llm_response` stays the transport: no provider, timeout or embedding change.
- One `llm_stats` line per call; `conversation_id` is a field on it, never a second line.
- The tool-round log keeps the current shape - tool, args (200 chars), response size and a 500-char body - plus the conversation id.
- Audio priority is untouched: the priority-gate cancel hook stays registered per call in `_call_live_llm`, cleared in `finally`.
- Tests stay dependency-light: fake transports only, no DB, no network. Follow the import style of the neighboring test module (`tests/test_live_notes.py` for live, `tests/test_llm_reliability.py` for common).
- Every `python3 -m py_compile` of a changed file passes; `git -c core.whitespace=cr-at-eol diff --check` is clean before each commit.

## Review Focus

Most likely to bite, in order - each is pinned by a test in the task that owns the code:

1. A tool call whose `arguments` are not valid JSON → reported to the model as a tool result, not raised.
2. A tool that raises an unexpected exception → the model is told; only `raise_tool_errors` types re-raise, and `CancelledError` always propagates.
3. The round cap reached while the model still asks for tools → the last content is returned, no infinite loop.
4. `refresh_prompt` after a tool round → appended, never substituted; the earlier messages stay byte-identical.
5. `history_seed` dicts → copied, never mutated; the caller's list is unchanged after `run()`.
6. A retry after a failed attempt → `reset()` restores the exact seed conversation and the `conversation_id` is unchanged.

---

### Task 1: conversation_id on the LLM stats line

**Files:**
- Modify: `mem-mcp/src/mem_mcp/core/common.py`
- Test: `mem-mcp/tests/test_llm_reliability.py`

**Interfaces:**
- Consumes: `log_llm_stats(**fields)` (`common.py:200`) and the `fields` dict assembled before the call at `common.py:1164`.
- Produces: `get_llm_response(..., conversation_id: str = "")` - the harness (Task 2) passes it.

- [ ] **Step 1: Write the failing tests**

In `LlmStatsLogTests` (`test_llm_reliability.py:524`), following that class's existing recorder pattern:

```python
async def test_conversation_id_lands_in_the_stats_line(self):
    # ... same fake HTTP response as the neighboring stats test ...
    await get_llm_response("hi", conversation_id="conv-123")
    self.assertEqual(recorder[-1].get("conversation_id"), "conv-123")

async def test_an_empty_conversation_id_adds_no_key(self):
    await get_llm_response("hi")
    self.assertNotIn("conversation_id", recorder[-1])
```

- [ ] **Step 2: Run and verify RED**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_reliability.LlmStatsLogTests -v`
Expected: FAIL - `TypeError: get_llm_response() got an unexpected keyword argument 'conversation_id'`.

- [ ] **Step 3: Implement**

In `get_llm_response`'s signature (`common.py:1051`), add after `api_key: str = ""`:

```python
                           conversation_id: str = ""):
```

Where the stats `fields` dict is assembled before `log_llm_stats(**fields)` (`common.py:1164`):

```python
if conversation_id:
    fields["conversation_id"] = conversation_id
```

- [ ] **Step 4: Run and verify GREEN**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_reliability -v`
Expected: PASS, no other test changed.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/core/common.py mem-mcp/tests/test_llm_reliability.py
git commit -m "feat(llm): carry a conversation id on the stats line"
```

---

### Task 2: LLMCall core - one round, no tools

**Files:**
- Create: `mem-mcp/src/mem_mcp/core/llm_harness.py`
- Test: `mem-mcp/tests/test_llm_harness.py` (new)

**Interfaces:**
- Consumes: `get_llm_response(prompt, ..., history=None, return_message=False, label="", format=None, conversation_id="")` from Task 1.
- Produces (imported by Tasks 3-5):

```python
class LLMCall:
    def __init__(self, prompt, *, system="", model="", base_url="", options=None,
                 num_predict=0, tools=None, run_tool=None, refresh_prompt=None,
                 parse=None, response_format=None, history_seed=None,
                 label="", max_rounds=0, raise_tool_errors=(),
                 conversation_id=""):
        ...
    conversation_id: str   # conversation_id or uuid.uuid4().hex
    messages: list         # the live conversation: seed copies + appended turns
    async def run(self, sampling=None) -> str: ...
    def reset(self) -> None: ...   # restore messages from the seed copies
```

- [ ] **Step 1: Write the failing tests**

New `tests/test_llm_harness.py` (std lib `unittest`, `unittest.mock.patch`). Fake transport:

```python
class _FakeTransport:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []
    async def __call__(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        return self.script.pop(0)
```

Tests (patch `llm_harness.get_llm_response` with the fake):
- `test_the_conversation_is_system_seed_then_prompt`: seed `[{"role": "user", "content": "earlier"}]` → `fake.calls[0]["history"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "earlier"}, {"role": "user", "content": "now"}]`.
- `test_the_call_forwards_its_settings`: label, `format` (only when `response_format` is not None), `num_predict`, and `options` merged with `sampling` (`options={"num_ctx": 65536}`, `run(sampling={"temperature": 0.2})` → `{"num_ctx": 65536, "temperature": 0.2}`).
- `test_the_conversation_id_is_generated_and_forwarded`: default id is 32 hex chars; `conversation_id="conv-1"` is passed through to the transport.
- `test_the_seed_is_copied_not_mutated`: after `run()`, the caller's seed list is unchanged.
- `test_parse_is_applied_to_the_answer`: `parse=lambda text: text.upper()` returns `"OK"` for content `"ok"`.

- [ ] **Step 2: Run and verify RED**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`
Expected: FAIL - `ModuleNotFoundError: No module named 'llm_harness'`.

- [ ] **Step 3: Implement**

`llm_harness.py`: module docstring explaining it owns one conversation (messages, tools, prefix, logging); `logger = logging.getLogger("mem.llm")`; `import uuid`, `from common import get_llm_response`. `__init__` stores the settings, `self.conversation_id = conversation_id or uuid.uuid4().hex`, builds `self._seed = [system?] + [dict(m) for m in history_seed or ()] + [{"role": "user", "content": prompt}]` and `self.messages = [dict(m) for m in self._seed]`. `run()` calls:

```python
message = await get_llm_response(
    self.prompt, model=self.model, base_url=self.base_url,
    num_predict=self.num_predict,
    options={**self.options, **(sampling or {})},
    history=list(self.messages), return_message=True,
    conversation_id=self.conversation_id,
    **({"label": self.label} if self.label else {}),
    **({"format": self.response_format} if self.response_format is not None else {}),
)
content = message.get("content") or ""
return self.parse(content) if self.parse else content
```

- [ ] **Step 4: Run and verify GREEN**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/core/llm_harness.py mem-mcp/tests/test_llm_harness.py
git commit -m "feat(llm): add a conversation harness with a correlation id"
```

---

### Task 3: The tool loop - honor, append, log, cap

**Files:**
- Modify: `mem-mcp/src/mem_mcp/core/llm_harness.py`
- Test: `mem-mcp/tests/test_llm_harness.py`

**Interfaces:**
- Consumes: Task 2's `LLMCall` and fake transport.
- Produces: `run()` returns the final content after at most `max_rounds + 1` transport calls (rounds = extra rounds after the first call, mirroring `_turns`' `range(rounds + 1)`).

- [ ] **Step 1: Write the failing tests**

- `test_a_tool_call_is_honoured_and_appended`: script `[{"content": "", "tool_calls": [{"function": {"name": "lookup", "arguments": "{\"id\": 1}"}}]}, {"content": "done"}]`, `run_tool` records `("lookup", {"id": 1})` and returns "fact body", `max_rounds=1` → returns `"done"`; `fake.calls[1]["history"]` ends with the assistant turn (`tool_calls` kept) then `{"role": "tool", "content": "fact body"}`.
- `test_the_prefix_is_never_rewritten` (Review Focus 4): with `refresh_prompt=lambda: "refreshed"`, the second call's history starts with the first call's history unchanged, and the last message is `{"role": "user", "content": "refreshed"}`.
- `test_an_empty_refresh_is_not_appended`: `refresh_prompt=lambda: ""` → no trailing empty user message.
- `test_invalid_tool_arguments_are_reported_to_the_model` (Review Focus 1): arguments `"not json"` → the tool message is `"lookup: the arguments were not valid JSON"` and `run_tool` was not called.
- `test_a_failing_tool_is_reported_unless_it_is_a_raise_type` (Review Focus 2): a tool raising `ValueError` → tool message `"lookup failed: boom"`; raising an instance of a class passed in `raise_tool_errors` → propagates.
- `test_the_round_cap_returns_the_last_content` (Review Focus 3): the script always asks for a tool, `max_rounds=1` → exactly 2 transport calls, returns the last content.
- `test_each_tool_round_is_logged_with_the_conversation_id`: `assertLogs("mem.llm", "INFO")` records the tool name, the response size and the conversation id.

- [ ] **Step 2: Run and verify RED**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`
Expected: FAIL - tool-call tests fail because `run()` ignores `tool_calls`.

- [ ] **Step 3: Implement**

`run()` loops `for round_index in range(max(0, int(self.max_rounds)) + 1)`. After the transport call, take `calls = message.get("tool_calls") or []`; if `calls and self.run_tool is not None and round_index < self.max_rounds`: append `{"role": "assistant", "content": message.get("content") or "", "tool_calls": calls}`, then for each call parse `function["arguments"]` (JSON string → dict; invalid → result string, dict → as is, else `{}`), call `self.run_tool(name, args)` catching `Exception` (re-raise `self.raise_tool_errors` types; log a warning; result `f"{name} failed: {exc}"`), append `{"role": "tool", "content": result}`, log one INFO line per round (`tool %s args=%s response=%d chars: %s`, args capped at 200, body at 500 - the format moved from `_call_live_llm._log_tool`), then if `refresh_prompt` returns a non-empty string append `{"role": "user", "content": refreshed}`, and `continue`. Otherwise return the content (parsed when `parse` is set).

- [ ] **Step 4: Run and verify GREEN**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/core/llm_harness.py mem-mcp/tests/test_llm_harness.py
git commit -m "feat(llm): run multi-turn tool loops in the harness"
```

---

### Task 4: Migrate live notes onto the harness

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`_call_live_llm` at 3820; delete `_turns` 3918, `_run_tool_call` 3885, `_log_tool` 3869; the `refresh_prompt` closure in `_refresh_note` ~4554)
- Test: `mem-mcp/tests/test_live_notes.py` (`test_a_tool_refresh_replaces_the_newest_user_message_in_seeded_history` at 4712, `test_a_retry_rebuilds_from_the_same_seed_without_failed_tool_turns` at 4688, the `_call_live_llm` refresh tests at 4475-4530)

**Interfaces:**
- Consumes: `LLMCall` from Task 3.
- Produces: `_call_live_llm` keeps its exact outer signature (every `_call_live_llm` fake in `test_live_transcript.py:4751` keeps working).

- [ ] **Step 1: Write the failing expectations**

In `test_live_notes.py` rename `test_a_tool_refresh_replaces_the_newest_user_message_in_seeded_history` to `test_a_tool_refresh_appends_the_newest_user_message`: the seeded history is unchanged up to the tool turns and the refreshed prompt is the **last** message (replace the `self.assertEqual(second[5], ...)` index pin with an assertion on the tail and on the untouched prefix). Extend `test_a_retry_rebuilds_from_the_same_seed_without_failed_tool_turns` (Review Focus 6) to assert the `conversation_id` passed to the transport is the same on both attempts. Leave every other assertion intact. Run the two tests to see the new one fail against today's replace behavior.

Run: `cd mem-mcp && python3 -m unittest tests.test_live_notes -k refresh -v`
Expected: the renamed test FAILS (the refreshed message is at index 5, not appended).

- [ ] **Step 2: Implement**

In `_call_live_llm`, before the attempt loop:

```python
call = LLMCall(
    prompt, system=system, model=model or SMALL_MODEL,
    base_url=SMALL_LLM_URL if base_url is None else base_url,
    options={"num_ctx": LIVE_CONTEXT_TOKENS},
    num_predict=max(1, int(num_predict)),
    tools=tools or None, run_tool=run_tool, refresh_prompt=refresh_prompt,
    history_seed=history_seed, label=label,
    max_rounds=max(0, LIVE_TOOL_ROUNDS),
    raise_tool_errors=(NoteJobDeferred, LiveNoteError),
)
```

and in the attempt loop replace the history construction and `_turns` call with `call.reset()` then `answer = await call.run(sampling)`. Delete `_turns`, `_run_tool_call`, `_log_tool`. Keep the gate registration/clear, `_unload_asr`, the retry conditions and the parse placement byte-identical.

In `_refresh_note`'s `refresh_prompt` closure (~4554), return
`"The note changed while you worked. This is its current state and it supersedes the earlier prompt.\n\n" + build_live_prompt(...)`.

- [ ] **Step 3: Run and verify GREEN**

Run: `cd mem-mcp && python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`
Expected: PASS (adapt only fakes whose call shape changed; never weaken an assertion).

- [ ] **Step 4: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py
git commit -m "refactor(live): drive note calls through the harness"
```

---

### Task 5: Migrate the brief call site

**Files:**
- Modify: `mem-mcp/src/mem_mcp/domain/brief_manager.py:195`
- Test: `mem-mcp/tests/test_briefing.py`

**Interfaces:**
- Consumes: `LLMCall` from Task 3.
- Produces: the same `reply` string to the caller; no other change.

- [ ] **Step 1: Adapt the fake, then run**

The briefing tests patch `brief_manager.get_llm_response`; the harness calls `llm_harness.get_llm_response`, so retarget the patch. Run first to see it fail for the right reason (the real transport would be hit):

Run: `cd mem-mcp && python3 -m unittest tests.test_briefing -v`
Expected after retargeting: PASS with the unchanged assertions.

- [ ] **Step 2: Implement**

Replace the `get_llm_response(...)` call with `await LLMCall(prompt, system=..., model=..., base_url=..., num_predict=..., label=...).run()` forwarding exactly the same settings, and import `LLMCall` from `llm_harness`.

- [ ] **Step 3: Run and verify GREEN**

Run: `cd mem-mcp && python3 -m unittest tests.test_briefing -v`
Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add mem-mcp/src/mem_mcp/domain/brief_manager.py mem-mcp/tests/test_briefing.py
git commit -m "refactor(brief): call the model through the harness"
```

---

### Task 6: Documentation and full verification

**Files:**
- Create: `docs/llm-harness.md`
- Modify: `AGENTS.md` (Document Map row), `docs/live-notes.md` (the note call now goes through the harness; refresh is appended)

- [ ] **Step 1: Write the docs**

`docs/llm-harness.md`: what `LLMCall` owns (messages, tools, prefix, logging), the prefix rule, the conversation id, the tool-round log format, `reset()`/retry semantics, and the migration status (live notes and brief done, the rest by module). One row in `AGENTS.md`'s Document Map: `docs/llm-harness.md` | the generic LLM conversation harness (prefix rule, conversation id, tool loop).

- [ ] **Step 2: Run the full documented suite**

Run the 31-module suite from `AGENTS.md` in `mem-mcp/` (do not chain it with the commit).
Expected: `OK`, every module green.

- [ ] **Step 3: Commit**

```bash
git add docs/llm-harness.md AGENTS.md docs/live-notes.md
git commit -m "docs(llm): document the conversation harness"
```
