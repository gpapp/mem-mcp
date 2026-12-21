# Chat Context: clock priming, tool-aware history, context meter and compaction

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the chat tab a primed clock, next-turn memory of tool rounds, a visible context meter and an in-place compaction action, and make the tool-step twisties dependable.

**Architecture:** All context logic is server-side in `chat_manager.py` (history sanitisation, compaction transcript, folding) so it is unit-testable without a browser; `chat.js` only stores conversation state, renders, and estimates the meter. Usage counts flow from `common.get_llm_response` through `LLMCall.usage` to a new `usage` stream event. The compaction prompt is a shipped file under `templates/prompts/chat/`.

**Tech Stack:** Python 3 stdlib + FastAPI + sse-starlette (server), plain ES5-style JS in `templates/chat.js` (client), `unittest` suites run from `mem-mcp/`, `node --check` for the JS.

**Spec:** `docs/superpowers/specs/2026-12-21-chat-context-and-compaction-design.md`

## Global Constraints

- Read-only chat tools only: never add a mutating tool to `CHAT_TOOLS`.
- The browser is untrusted: every new request field is type-checked and bounded server-side.
- Prompt prose lives in `templates/prompts/` and is loaded with `from prompts import load_prompt`.
- A new env knob must appear in `.env.example` and `docker-compose.yml`, or `tests.test_env_wiring` fails.
- The primed clock line changes only at compaction; it is never part of a compaction transcript or summary.
- `MEM_CHAT_CONTEXT_TOKENS` defaults to 16332 and must track `OLLAMA_CONTEXT_LENGTH` (same comment as `MEM_MERGE_CONTEXT_TOKENS`).
- Shared working tree: work on branch `2026-12-21-chat-context`; `git status --short` before every commit; commit only your own files by path; never revert, stash or commit another session's changes.
- Every commit: `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` clean and the touched suites green.

## Review Focus

1. **The clock line drifting between turns** - any per-request timestamp defeats the KV prefix cache; the same conversation must send a byte-identical system prompt until it is compacted.
2. **Summary truncation eating the latest state** - the marker plus its prefix must fit `MAX_HISTORY_CHARS`, or the tail of the summary (what was being discussed last) is silently cut.
3. **The compacted context dropped by the trim** - if the marker counts inside the 8-turn/12k budget it is the first thing evicted, silently undoing the compaction.
4. **Tool findings lost in history** - steps must survive the fold with their caps, or the "loses context immediately" bug persists.
5. **A meter that crashes or lies when counts are missing** - Ollama may omit `prompt_eval_count`/`eval_count`; the usage event must be skipped and the UI must render a dash, never `undefined`.

## File structure

- `mem-mcp/src/mem_mcp/core/common.py` - add usage counts to the returned message.
- `mem-mcp/src/mem_mcp/core/llm_harness.py` - record the last round's usage.
- `mem-mcp/src/mem_mcp/api/chat_manager.py` - clock, history, meter, compaction.
- `mem-mcp/templates/chat.js` / `chat_tab.html` / `chat.css` - the frontend.
- `mem-mcp/templates/prompts/chat/compact-system.md` - the summarisation prompt.
- `mem-mcp/tests/test_chat.py`, `test_llm_reliability.py`, `test_llm_harness.py` - the tests.
- `.env.example`, `docker-compose.yml` - the new knob.
- `docs/features.md`, `docs/focused-tests.md`, `README.md` - documentation.

---

### Task 1: Usage counts through the transport and the harness

**Files:**
- Modify: `mem-mcp/src/mem_mcp/core/common.py` (the `return_message` branch, ~line 1389)
- Modify: `mem-mcp/src/mem_mcp/core/llm_harness.py`
- Test: `mem-mcp/tests/test_llm_reliability.py`, `mem-mcp/tests/test_llm_harness.py`

**Interfaces:**
- Produces: `get_llm_response(..., return_message=True)` returns `{"role", "content", "tool_calls", "usage": {"prompt_tokens": int|None, "answer_tokens": int|None}}`.
- Produces: `LLMCall.usage: dict` - the last round's usage dict, `{}` until a round reports one; `reset()` clears it.

- [ ] **Step 1: Write the failing transport test**

In `test_llm_reliability.py`, extend the helper (line 223) so extra payload keys can be supplied:

```python
def _ok(content="ok", **payload):
    return lambda url, body, n: FakeResponse(
        200, {"message": {"content": content}, **payload}
    )
```

and add to `HappyPathTests`:

```python
def test_the_usage_counts_ride_on_the_returned_message(self):
    ns = _load(self.rec, _ok("x", prompt_eval_count=11, eval_count=3))
    message = asyncio.run(ns[_FUNCTION]("p", return_message=True))
    self.assertEqual(message["content"], "x")
    self.assertEqual(message["usage"], {"prompt_tokens": 11, "answer_tokens": 3})

def test_a_payload_without_counts_still_reports_usage_keys(self):
    ns = _load(self.rec, _ok("x"))
    message = asyncio.run(ns[_FUNCTION]("p", return_message=True))
    self.assertEqual(message["usage"], {"prompt_tokens": None, "answer_tokens": None})
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_reliability.HappyPathTests.test_the_usage_counts_ride_on_the_returned_message -v`
Expected: FAIL with `KeyError: 'usage'`.

- [ ] **Step 3: Implement it in `common.py`**

In the `return_message` branch, add the key from the already-computed `counts` dict:

```python
"usage": {
    "prompt_tokens": counts.get("prompt_eval_count"),
    "answer_tokens": counts.get("eval_count"),
},
```

- [ ] **Step 4: Run it to verify it passes**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_reliability -v`
Expected: OK.

- [ ] **Step 5: Write the failing harness test**

In `test_llm_harness.py`, following the existing `mock.patch.object(llm_harness, "get_llm_response", transport)` pattern (line 71):

```python
def test_the_last_round_usage_is_recorded(self):
    async def transport(*args, **kwargs):
        return {"role": "assistant", "content": "hi", "tool_calls": [],
                "usage": {"prompt_tokens": 5, "answer_tokens": 2}}
    call = llm_harness.LLMCall(prompt="p")
    with mock.patch.object(llm_harness, "get_llm_response", transport):
        asyncio.run(call.run())
    self.assertEqual(call.usage, {"prompt_tokens": 5, "answer_tokens": 2})

def test_a_message_without_usage_leaves_usage_empty(self):
    async def transport(*args, **kwargs):
        return {"role": "assistant", "content": "hi", "tool_calls": []}
    call = llm_harness.LLMCall(prompt="p")
    with mock.patch.object(llm_harness, "get_llm_response", transport):
        asyncio.run(call.run())
    self.assertEqual(call.usage, {})
```

- [ ] **Step 6: Run it to verify it fails**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`
Expected: FAIL with `AttributeError: 'LLMCall' object has no attribute 'usage'`.

- [ ] **Step 7: Implement it in `llm_harness.py`**

In `reset()` add `self.usage = {}`; in `run()`, right after each `message = await get_llm_response(...)`, add:

```python
usage = message.get("usage") if isinstance(message, dict) else None
if usage:
    self.usage = dict(usage)
```

- [ ] **Step 8: Run it to verify it passes**

Run: `cd mem-mcp && python3 -m unittest tests.test_llm_harness tests.test_llm_reliability -v`
Expected: OK.

- [ ] **Step 9: Commit**

```bash
git add mem-mcp/src/mem_mcp/core/common.py mem-mcp/src/mem_mcp/core/llm_harness.py mem-mcp/tests/test_llm_reliability.py mem-mcp/tests/test_llm_harness.py
git commit -m "feat(llm): report usage counts from the transport and the harness"
```

---

### Task 2: Primed clock in the system prompt

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py`
- Modify: `mem-mcp/templates/chat.js`
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Produces: `format_context_time(value) -> str` - `""` when unusable, else `Current time: 2026-12-21 14:05 (UTC+01:00)` (no zone for a naive value).
- Modifies: `build_system_prompt(scope, context_time=None) -> str` - the clock line is appended last.
- Modifies: `run_chat_job(..., context_time=None)` and `ChatMessageRequest.contextTime: Optional[str] = None`.

- [ ] **Step 1: Write the failing tests**

In `PromptAndLimitsTests`:

```python
def test_the_clock_line_is_appended_last_only_when_it_parses(self):
    prompt = chat_manager.build_system_prompt(
        chat_manager.Scope(), "2026-12-21T13:05:00+01:00")
    self.assertEqual(prompt.splitlines()[-1],
                     "Current time: 2026-12-21 13:05 (UTC+01:00)")
    self.assertNotIn("Current time", chat_manager.build_system_prompt(chat_manager.Scope()))

def test_garbage_clock_values_are_ignored(self):
    for value in ("", "yesterday", "x" * 200, None, 123):
        self.assertEqual(chat_manager.format_context_time(value), "")

def test_the_clock_line_is_byte_stable_for_one_conversation(self):
    a = chat_manager.build_system_prompt(chat_manager.Scope(), "2026-12-21T13:05:00+01:00")
    b = chat_manager.build_system_prompt(chat_manager.Scope(), "2026-12-21T13:05:00+01:00")
    self.assertEqual(a, b)
```

Add to `JobTests` - first extend its helper so extra kwargs reach `run_chat_job`
(`def _run(self, gate=None, history=None, factory=FakeCall, **extra)` passes
`**extra`), then:

```python
def test_the_primed_clock_reaches_the_system_prompt(self):
    with mock.patch.object(chat_manager, "resolve_preset", return_value=("m", "http://m")), \
         mock.patch.object(chat_manager, "_llm_timeout", return_value=300):
        self._run(context_time="2026-12-21T13:05:00+01:00")
    self.assertIn("Current time: 2026-12-21 13:05 (UTC+01:00)",
                  FakeCall.instances[0].kwargs["system"])
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.PromptAndLimitsTests tests.test_chat.JobTests -v`
Expected: FAIL with `AttributeError: module 'chat_manager' has no attribute 'format_context_time'`.

- [ ] **Step 3: Implement them in `chat_manager.py`**

`from datetime import datetime, timedelta` at the top, then:

```python
def format_context_time(value) -> str:
    """The conversation's primed clock line, or '' when the value is unusable.

    The client owns the conversation, so it sends the timestamp it was primed
    with; repeating it keeps the system prompt byte-stable between turns
    (KV prefix-cache reuse) until a compaction re-primes it.
    """
    if not isinstance(value, str) or not value or len(value) > 64:
        return ""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return ""
    offset = moment.utcoffset()
    if offset is None:
        zone = ""
    elif offset == timedelta(0):
        zone = " (UTC)"
    else:
        minutes = int(offset.total_seconds() // 60)
        zone = f" (UTC{'+' if minutes >= 0 else '-'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d})"
    return f"Current time: {moment:%Y-%m-%d %H:%M}{zone}"
```

In `build_system_prompt`, after the existing lines:

```python
stamp = format_context_time(context_time)
if stamp:
    lines.append(stamp)
```

Add `context_time=None` to `run_chat_job` and pass it to `build_system_prompt(scope, context_time)`; add `contextTime: Optional[str] = None` to `ChatMessageRequest` and forward it in the route.

- [ ] **Step 4: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat -v`
Expected: OK.

- [ ] **Step 5: Wire the client**

In `chat.js`:

```js
function localIsoString(date) {
  const pad = (n) => String(Math.floor(Math.abs(n))).padStart(2, "0");
  const offset = -date.getTimezoneOffset();
  const base = new Date(date.getTime() - date.getTimezoneOffset() * 60000)
    .toISOString().slice(0, 19);
  return base + (offset >= 0 ? "+" : "-") + pad(offset / 60) + ":" + pad(offset % 60);
}
```

- A new conversation gets `primedAt: localIsoString(new Date())`.
- `chatSend` sends `contextTime`: `if (!active.primedAt) { active.primedAt = localIsoString(new Date(active.updatedAt || Date.now())); }` then include `contextTime: active.primedAt` in the POST body.

- [ ] **Step 6: Run the frontend checks**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: OK (`node --check` parses the new helper).

- [ ] **Step 7: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/templates/chat.js mem-mcp/tests/test_chat.py
git commit -m "feat(chat): prime the system prompt with the conversation clock"
```

---

### Task 3: Tool rounds in next-turn history

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py` (`sanitize_history`, ~line 248)
- Modify: `mem-mcp/templates/chat.js` (`chatSend` history builder)
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Constants: `MAX_HISTORY_STEPS = 3`, `MAX_HISTORY_STEP_CHARS = 600`, `MAX_HISTORY_TURN_CHARS = 6000`.
- Modifies: `sanitize_history(history)` - same signature and return shape (`[{"role", "content"}]`); assistant turns now fold their steps.

- [ ] **Step 1: Write the failing tests**

In `PromptAndLimitsTests`:

```python
def test_steps_fold_into_the_assistant_turn(self):
    turns = chat_manager.sanitize_history([{
        "role": "assistant", "content": "A",
        "steps": [{"tool": "search_facts", "result": "R1"},
                  {"tool": "diary_search_entries", "result": "R2"}]}])
    self.assertEqual(len(turns), 1)
    text = turns[0]["content"]
    self.assertTrue(text.startswith("A"))
    self.assertIn("[Tool search_facts returned]\nR1", text)
    self.assertIn("[Tool diary_search_entries returned]\nR2", text)
    self.assertLess(text.index("R1"), text.index("R2"))

def test_only_the_newest_three_steps_are_kept(self):
    steps = [{"tool": f"t{i}", "result": f"r{i}"} for i in range(5)]
    text = chat_manager.sanitize_history(
        [{"role": "assistant", "content": "A", "steps": steps}])[0]["content"]
    self.assertNotIn("r0", text)
    self.assertNotIn("r1", text)
    for kept in ("r2", "r3", "r4"):
        self.assertIn(kept, text)

def test_a_long_step_result_is_capped_with_an_ellipsis(self):
    text = chat_manager.sanitize_history([{
        "role": "assistant", "content": "A",
        "steps": [{"tool": "search_facts", "result": "x" * 701}]}])[0]["content"]
    self.assertIn("x" * 600 + "…", text)
    self.assertNotIn("x" * 601, text)

def test_steps_on_user_turns_and_malformed_steps_are_ignored(self):
    turns = chat_manager.sanitize_history([
        {"role": "user", "content": "U", "steps": [{"tool": "t", "result": "r"}]},
        {"role": "assistant", "content": "A",
         "steps": ["nope", {"tool": ""}, {"result": "x"}, {"tool": "t", "result": 7}]}])
    self.assertEqual(turns, [{"role": "user", "content": "U"},
                             {"role": "assistant", "content": "A"}])
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.PromptAndLimitsTests -v`
Expected: FAIL - the step text is absent.

- [ ] **Step 3: Implement them in `chat_manager.py`**

```python
def _fold_steps(steps) -> str:
    """Earlier tool rounds, one compact line each - the next turn's memory of them."""
    if not isinstance(steps, list):
        return ""
    kept = []
    for step in steps[-MAX_HISTORY_STEPS:]:
        if not isinstance(step, dict):
            continue
        tool, result = step.get("tool"), step.get("result")
        if not isinstance(tool, str) or not tool or not isinstance(result, str) or not result:
            continue
        if len(result) > MAX_HISTORY_STEP_CHARS:
            result = result[:MAX_HISTORY_STEP_CHARS] + "…"
        kept.append(f"[Tool {tool} returned]\n{result}")
    return "\n\n".join(kept)
```

In `sanitize_history`, after the per-turn `[:MAX_HISTORY_CHARS]` cap, for assistant turns only:

```python
if entry.get("role") == "assistant":
    folded = _fold_steps(entry.get("steps"))
    if folded:
        content = (content + "\n\n" + folded)[:MAX_HISTORY_TURN_CHARS]
```

- [ ] **Step 4: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat -v`
Expected: OK.

- [ ] **Step 5: Send full history with steps from the client**

In `chatSend`, replace the `slice(-8)` text-only builder with:

```js
const history = active.messages
  .filter((m) => (m.role === "user" || m.role === "assistant") && m.content)
  .map((m) => ({
    role: m.role,
    content: m.content,
    steps: (m.steps || []).map((s) => ({ tool: s.tool, result: s.result })),
  }));
```

(The server owns the budget; the browser no longer slices.)

- [ ] **Step 6: Pin the change and run the frontend checks**

In `FrontendTests.test_chat_js_parses`, add `self.assertNotIn("slice(-8)", source)`.

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: OK.

- [ ] **Step 7: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/templates/chat.js mem-mcp/tests/test_chat.py
git commit -m "feat(chat): carry tool rounds into next-turn history"
```

---

### Task 4: Context meter

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py`
- Modify: `mem-mcp/templates/chat_tab.html`, `chat.js`, `chat.css`
- Modify: `.env.example`, `docker-compose.yml`
- Test: `mem-mcp/tests/test_chat.py` (and `tests.test_env_wiring` for the knob)

**Interfaces:**
- Produces: `CHAT_CONTEXT_TOKENS = int(os.getenv("MEM_CHAT_CONTEXT_TOKENS") or 16332)`.
- Produces: `overhead_tokens() -> int` - `(len(build_system_prompt(Scope())) + len(json.dumps(tool_schemas())) + 2) // 3`.
- Modifies: `GET /api/chat/models` -> `{"models", "default", "contextTokens": CHAT_CONTEXT_TOKENS, "overheadTokens": overhead_tokens()}`.
- Produces: a `usage` stream event `{"type": "usage", "prompt_tokens": int|None, "answer_tokens": int|None}`, emitted before `answer` only when a count is not None.
- Client ids: `#chat-context-value`, `#chat-context-fill`, `#chat-context-last`.

- [ ] **Step 1: Write the failing tests**

Update `RouteTests.test_models_endpoint` to the new exact JSON:

```python
self.assertEqual(response.json(), {
    "models": [{"id": "small"}],
    "default": "small",
    "contextTokens": chat_manager.CHAT_CONTEXT_TOKENS,
    "overheadTokens": chat_manager.overhead_tokens(),
})
```

Add to `JobTests` (each wrapped in the usual
`mock.patch.object(chat_manager, "resolve_preset", return_value=("m", "http://m"))`
and `_llm_timeout` patches when it runs a job):

```python
def test_the_usage_event_precedes_the_answer(self):
    def factory(**kwargs):
        call = FakeCall(**kwargs)
        call.usage = {"prompt_tokens": 11, "answer_tokens": 3}
        return call
    job = self._run(factory=factory)
    events = [e for e in _drain(job) if e]
    self.assertEqual([e["type"] for e in events], ["step", "usage", "answer", "done"])
    self.assertEqual(events[1], {"type": "usage", "prompt_tokens": 11, "answer_tokens": 3})

def test_no_usage_event_when_counts_are_missing(self):
    job = self._run()  # FakeCall has no usage attribute
    types = [e["type"] for e in _drain(job) if e]
    self.assertNotIn("usage", types)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.RouteTests.test_models_endpoint tests.test_chat.JobTests -v`
Expected: FAIL - the models payload lacks the keys and no usage event exists.

- [ ] **Step 3: Implement the server side**

In `chat_manager.py` near the other limits:

```python
CHAT_CONTEXT_TOKENS = int(os.getenv("MEM_CHAT_CONTEXT_TOKENS") or 16332)
```

```python
def overhead_tokens() -> int:
    """Rough size of what every request carries before the conversation."""
    text = build_system_prompt(Scope()) + json.dumps(tool_schemas())
    return (len(text) + 2) // 3
```

In `run_chat_job`, after `answer = await call.run()`:

```python
usage = getattr(call, "usage", None) or {}
if usage.get("prompt_tokens") is not None or usage.get("answer_tokens") is not None:
    job.emit({"type": "usage", "prompt_tokens": usage.get("prompt_tokens"),
              "answer_tokens": usage.get("answer_tokens")})
```

In the models route, add the two keys.

- [ ] **Step 4: Wire the knob**

`.env.example` beside `MEM_MERGE_CONTEXT_TOKENS` (line ~157): `MEM_CHAT_CONTEXT_TOKENS=16332` under the same "must track OLLAMA_CONTEXT_LENGTH" comment; `docker-compose.yml` beside line ~156: `MEM_CHAT_CONTEXT_TOKENS: ${MEM_CHAT_CONTEXT_TOKENS:-16332}`.

- [ ] **Step 5: Run the server tests**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat tests.test_env_wiring -v`
Expected: OK.

- [ ] **Step 6: Build the meter UI**

`chat_tab.html`, in the sidebar above `.srv-status`:

```html
<div class="chat-context">
  <div class="chat-context-head"><span>Context</span><span id="chat-context-value">-</span></div>
  <div class="chat-context-bar"><div id="chat-context-fill"></div></div>
  <div class="chat-context-last" id="chat-context-last"></div>
</div>
```

`chat.css`: a track with a bordered bar, `#chat-context-fill` a width-percent filled div, muted small text, a warning colour above 80%.

`chat.js`:

```js
let contextLimit = 0;
let overheadTokens = 0;
let lastUsage = null;

function contextChars() {
  const marker = lastMarkerIndex(active ? active.messages : []);
  let chars = 0;
  (active ? active.messages : []).slice(marker).forEach((m) => {
    chars += (m.content || "").length + JSON.stringify(m.steps || []).length;
  });
  return chars;
}

function renderContextMeter() {
  const value = el("chat-context-value");
  if (!value) return;
  const estimate = overheadTokens + Math.ceil(contextChars() / 3);
  value.textContent = contextLimit
    ? "~" + fmtTokens(estimate) + " / " + fmtTokens(contextLimit) + " tokens"
    : "-";
  const fill = el("chat-context-fill");
  if (fill) {
    const pct = contextLimit ? Math.min(100, Math.round((estimate / contextLimit) * 100)) : 0;
    fill.style.width = pct + "%";
    fill.classList.toggle("warn", pct >= 80);
  }
  const last = el("chat-context-last");
  if (last) {
    last.textContent = lastUsage && (lastUsage.prompt_tokens != null || lastUsage.answer_tokens != null)
      ? "last: " + fmtTokens(lastUsage.prompt_tokens || 0) + " in / " + (lastUsage.answer_tokens || 0) + " out"
      : "";
  }
}

function fmtTokens(n) { return n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n); }
```

`lastMarkerIndex(messages)` returns the index of the last `role === "compact"` message or 0. Set `contextLimit`/`overheadTokens` from the models response; in `handleEvent` on `usage`: `lastUsage = data; renderContextMeter();`; call `renderContextMeter()` from `chatRenderMessages` and on conversation switch. The estimate is deliberately approximate (chars/3); the `last:` line is the server's real count.

- [ ] **Step 7: Pin the markup and run the frontend checks**

Add `"chat-context-value"`, `"chat-context-fill"`, `"chat-context-last"` to the id loop in `FrontendTests.test_chat_partial_has_the_controls_and_assets`, and `self.assertIn("prompt_tokens != null", source)` to `test_chat_js_parses` (the missing-counts guard).

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: OK.

- [ ] **Step 8: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/templates/chat_tab.html mem-mcp/templates/chat.js mem-mcp/templates/chat.css .env.example docker-compose.yml mem-mcp/tests/test_chat.py
git commit -m "feat(chat): show context usage in the sidebar"
```

---

### Task 5: Compaction on the server

**Files:**
- Create: `mem-mcp/templates/prompts/chat/compact-system.md`
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py`
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Produces: `COMPACT_SYSTEM_PROMPT = load_prompt("chat/compact-system")`.
- Constants: `MAX_COMPACT_MESSAGES = 400`, `MAX_COMPACT_TOTAL_CHARS = 200000`, `MAX_COMPACT_STEPS = 8`, `MAX_COMPACT_STEP_CHARS = 1500`, `COMPACT_TARGET_CHARS = 3000`, `MAX_COMPACT_SUMMARY_CHARS = 3900`, `COMPACT_PREFIX = "[Compacted context from earlier]\n"`.
- Produces: `compact_transcript(messages) -> str`.
- Produces: `split_transcript(text, budget) -> list[str]`.
- Produces: `build_compact_prompt(transcript, previous_summary="") -> str`.
- Produces: `run_compact_job(job, *, user, preset, messages, gate=None, llm_factory=None)` - emits `compact-progress`, `summary`, `error`, `blocked`, `done`.
- Produces: `ChatCompactRequest(messages: list[dict] = [], preset: str = "small")` and `POST /api/chat/compact -> {"jobId"}`.
- Modifies: `sanitize_history` - a `compact` marker becomes one leading user turn `COMPACT_PREFIX + summary` and every earlier turn is dropped; the marker is kept outside the 8-turn/12k budget (a ruling on the design's "counts as one turn": inside the budget, the marker is the first thing evicted and the compaction is silently undone; the marker is capped at `MAX_HISTORY_CHARS` so the worst case stays bounded).

Ruling: the compact request carries no scope ids - it runs no tools, and the summary must reflect the conversation, not the toolbar.

- [ ] **Step 1: Write the failing transcript tests**

In `PromptAndLimitsTests`:

```python
def test_the_transcript_starts_at_the_last_marker(self):
    text = chat_manager.compact_transcript([
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "compact", "content": "old summary"},
        {"role": "user", "content": "new question"},
        {"role": "assistant", "content": "new answer"},
    ])
    self.assertNotIn("old question", text)
    self.assertNotIn("old answer", text)
    self.assertIn("PREVIOUS SUMMARY:\nold summary", text)
    self.assertIn("USER:\nnew question", text)
    self.assertIn("ASSISTANT:\nnew answer", text)
    self.assertEqual(chat_manager.compact_transcript([{"role": "user", "content": "q"}]),
                     "USER:\nq")

def test_the_transcript_keeps_tool_lines_with_their_own_caps(self):
    text = chat_manager.compact_transcript([{
        "role": "assistant", "content": "A",
        "steps": [{"tool": f"t{i}", "result": "y" * 1600} for i in range(10)]}])
    self.assertEqual(text.count("[Tool "), 8)          # MAX_COMPACT_STEPS
    self.assertIn("y" * 1500, text)                     # MAX_COMPACT_STEP_CHARS
    self.assertNotIn("y" * 1501, text)
    self.assertNotIn("t0 returned", text)               # oldest dropped

def test_the_transcript_is_bounded_by_chars_and_messages(self):
    long_text = chat_manager.compact_transcript(
        [{"role": "user", "content": f"m{i} " + "z" * 1000} for i in range(300)])
    self.assertLessEqual(len(long_text), chat_manager.MAX_COMPACT_TOTAL_CHARS + 2000)
    self.assertIn("m299", long_text)                    # newest kept
    self.assertNotIn("m0 ", long_text)                  # oldest dropped first
    many = chat_manager.compact_transcript(
        [{"role": "user", "content": "small"} for _ in range(500)])
    self.assertEqual(many.count("USER:"), chat_manager.MAX_COMPACT_MESSAGES)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.PromptAndLimitsTests -v`
Expected: FAIL with `AttributeError: module 'chat_manager' has no attribute 'compact_transcript'`.

- [ ] **Step 3: Implement `compact_transcript` and the constants**

Write `templates/prompts/chat/compact-system.md` (the role: a precise conversation summariser; keep the goal, facts with record ids, tool findings, decisions, open questions, what was being discussed last; no timestamps, no system-prompt restating; plain Markdown, no preamble). Then in `chat_manager.py` add `from prompts import load_prompt`, `COMPACT_SYSTEM_PROMPT = load_prompt("chat/compact-system")`, the constants, and:

```python
def compact_transcript(messages) -> str:
    """The conversation to summarise: after the last marker, bounded, with tool lines."""
    entries = [m for m in messages or []
               if isinstance(m, dict) and m.get("role") in ("user", "assistant", "compact")
               and isinstance(m.get("content"), str) and m["content"].strip()]
    start = max([i for i, m in enumerate(entries) if m["role"] == "compact"] or [0])
    entries = entries[start:]
    kept, total = [], 0
    for entry in reversed(entries):
        size = len(entry["content"]) + (len(json.dumps(entry.get("steps"))) if entry.get("steps") else 0)
        if kept and (len(kept) >= MAX_COMPACT_MESSAGES or total + size > MAX_COMPACT_TOTAL_CHARS):
            break
        kept.append(entry)
        total += size
    lines = []
    for entry in reversed(kept):
        role, content = entry["role"], entry["content"].strip()
        if role == "compact":
            lines.append("PREVIOUS SUMMARY:\n" + content[:MAX_COMPACT_SUMMARY_CHARS])
        elif role == "user":
            lines.append("USER:\n" + content[:MAX_MESSAGE_CHARS])
        else:
            text = "ASSISTANT:\n" + content
            folded = _fold_compact_steps(entry.get("steps"))
            lines.append(text + ("\n\n" + folded if folded else ""))
    return "\n\n".join(lines)
```

`_fold_compact_steps` mirrors `_fold_steps` with `MAX_COMPACT_STEPS`/`MAX_COMPACT_STEP_CHARS` (share one helper with caps as parameters instead of duplicating).

- [ ] **Step 4: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.PromptAndLimitsTests -v`
Expected: OK.

- [ ] **Step 5: Write the failing job tests**

In `JobTests`, add a helper mirroring `_run` (it patches `resolve_preset` and
`_llm_timeout` itself) and a summary-only fake:

```python
def _run_compact(self, messages, factory):
    job = self._job()
    with mock.patch.object(chat_manager, "resolve_preset", return_value=("m", "http://m")), \
         mock.patch.object(chat_manager, "_llm_timeout", return_value=300):
        asyncio.run(chat_manager.run_compact_job(
            job, user="alice", preset="small", messages=messages,
            gate=FakeGate(), llm_factory=factory))
    return job

def test_the_compact_job_folds_parts_and_streams_them(self):
    prompts = []
    class SummaryCall:
        def __init__(self, **kwargs):
            prompts.append(kwargs["prompt"])
        async def run(self):
            return "summary"
    with mock.patch.object(chat_manager, "split_transcript", lambda text, budget: ["part1", "part2"]):
        job = self._run_compact([{"role": "user", "content": "q" * 200000}], SummaryCall)
    events = [e for e in _drain(job) if e]
    self.assertEqual([e["type"] for e in events],
                     ["compact-progress", "compact-progress", "summary", "done"])
    self.assertEqual([e["part"] for e in events[:2]], [1, 2])
    self.assertIn("part2", prompts[1])        # the second call folds the first summary in

def test_an_empty_conversation_is_an_error_not_a_summary(self):
    job = self._run_compact([{"role": "user", "content": "  "}], FakeCall)
    types = [e["type"] for e in _drain(job) if e]
    self.assertEqual(types, ["error", "done"])
```

- [ ] **Step 6: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.JobTests -v`
Expected: FAIL with `AttributeError: module 'chat_manager' has no attribute 'run_compact_job'`.

- [ ] **Step 7: Implement `split_transcript`, `build_compact_prompt` and `run_compact_job`**

```python
def split_transcript(text, budget) -> list:
    """Whole lines packed into parts of at most `budget` characters."""
    parts, current, size = [], [], 0
    for line in text.splitlines(keepends=True):
        if current and size + len(line) > budget:
            parts.append("".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line)
    if current:
        parts.append("".join(current))
    return parts or [""]

def build_compact_prompt(transcript, previous_summary="") -> str:
    parts = []
    if previous_summary:
        parts.append("Summary of the conversation so far:\n" + previous_summary)
    parts.append(f"Target length: about {COMPACT_TARGET_CHARS} characters.")
    parts.append("Conversation:\n" + transcript)
    return "\n\n".join(parts)
```

`run_compact_job` mirrors `run_chat_job`'s gate/cancel/finally skeleton (same blocked messages, `MCP_CALL_USER`, `register_llm_cancel`, `done` + `job.finish()` in `finally`), resolves the preset, builds the transcript, and folds:

```python
transcript = compact_transcript(messages)
if not transcript.strip():
    job.emit({"type": "error", "message": "There is nothing to compact yet."})
    return
room = max(1000, CHAT_CONTEXT_TOKENS * 3 - len(COMPACT_SYSTEM_PROMPT) - 4000)
parts = split_transcript(transcript, room)
summary = ""
for index, part in enumerate(parts, 1):
    job.emit({"type": "compact-progress", "part": index, "parts": len(parts)})
    call = llm_factory(prompt=build_compact_prompt(part, summary),
                       system=COMPACT_SYSTEM_PROMPT, model=model, base_url=base_url,
                       options={"temperature": 0.2}, num_predict=1200,
                       timeout=_llm_timeout(), label="chat-compact")
    summary = (await call.run() or "").strip()
if not summary:
    job.emit({"type": "error", "message": "The model returned an empty summary."})
    return
job.emit({"type": "summary", "markdown": summary[:MAX_COMPACT_SUMMARY_CHARS]})
```

- [ ] **Step 8: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.JobTests -v`
Expected: OK.

- [ ] **Step 9: Write the failing marker-in-history tests**

In `PromptAndLimitsTests`:

```python
def test_a_marker_becomes_one_context_turn_and_drops_earlier_turns(self):
    turns = chat_manager.sanitize_history([
        {"role": "user", "content": "old"},
        {"role": "compact", "content": "S"},
        {"role": "user", "content": "new"}])
    self.assertEqual([t["role"] for t in turns], ["user", "user"])
    self.assertTrue(turns[0]["content"].startswith(chat_manager.COMPACT_PREFIX))
    self.assertIn("S", turns[0]["content"])
    self.assertEqual(turns[1]["content"], "new")

def test_the_last_marker_wins(self):
    turns = chat_manager.sanitize_history([
        {"role": "compact", "content": "first"},
        {"role": "user", "content": "u"},
        {"role": "compact", "content": "second"}])
    text = "\n".join(t["content"] for t in turns)
    self.assertNotIn("first", text)
    self.assertIn("second", text)

def test_the_marker_survives_a_full_budget(self):
    history = [{"role": "compact", "content": "S"}]
    history += [{"role": "user", "content": "x" * 4000} for _ in range(12)]
    turns = chat_manager.sanitize_history(history)
    self.assertIn(chat_manager.COMPACT_PREFIX, turns[0]["content"])

def test_a_full_length_summary_is_not_truncated(self):
    summary = "s" * chat_manager.MAX_COMPACT_SUMMARY_CHARS
    turns = chat_manager.sanitize_history([{"role": "compact", "content": summary}])
    self.assertTrue(turns[0]["content"].endswith("s"))
    self.assertEqual(len(turns[0]["content"]),
                     len(chat_manager.COMPACT_PREFIX) + chat_manager.MAX_COMPACT_SUMMARY_CHARS)
```

- [ ] **Step 10: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.PromptAndLimitsTests -v`
Expected: FAIL - the marker is currently dropped.

- [ ] **Step 11: Implement marker handling in `sanitize_history`**

Split the marker out before the existing cleaning, then prepend it:

```python
marker = None
entries = list(history or [])
indexes = [i for i, e in enumerate(entries)
           if isinstance(e, dict) and e.get("role") == "compact"
           and isinstance(e.get("content"), str) and e["content"].strip()]
if indexes:
    marker = entries[indexes[-1]]
    entries = entries[indexes[-1] + 1:]
# ... the existing clean/budget loop over entries, producing `final` ...
if marker:
    context = {"role": "user",
               "content": (COMPACT_PREFIX + marker["content"].strip())[:MAX_HISTORY_CHARS]}
    return [context] + final
return final
```

- [ ] **Step 12: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat -v`
Expected: OK.

- [ ] **Step 13: Write the failing route tests**

In `RouteTests`:

```python
def test_compact_needs_messages(self):
    response = self.client.post("/api/chat/compact", json={"messages": []})
    self.assertEqual(response.status_code, 400)

def test_compact_creates_a_job(self):
    with mock.patch.object(chat_manager, "run_compact_job"), \
         mock.patch.object(chat_manager, "resolve_preset", return_value=("m", "u")):
        response = self.client.post("/api/chat/compact",
                                    json={"preset": "small",
                                          "messages": [{"role": "user", "content": "q"}]})
        self.assertEqual(response.status_code, 200)
        job_id = response.json()["jobId"]
        self.assertIn(job_id, chat_manager.JOBS)
        chat_manager.JOBS.pop(job_id).task.cancel()
```

- [ ] **Step 14: Run them to verify they fail**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.RouteTests -v`
Expected: FAIL with 404 (route missing).

- [ ] **Step 15: Implement the request model and route**

```python
class ChatCompactRequest(BaseModel):
    messages: list[dict] = []
    preset: str = "small"
```

```python
@web_app.post("/api/chat/compact")
async def compact(request: Request, payload: ChatCompactRequest):
    user = require_user(request)
    if not payload.messages:
        raise HTTPException(400, "There is nothing to compact yet.")
    try:
        resolve_preset(payload.preset)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    job = create_job(user)
    job.task = asyncio.create_task(run_compact_job(
        job, user=user, preset=payload.preset, messages=payload.messages))
    sweep_jobs()
    return JSONResponse({"jobId": job.id})
```

(Placed inside `register_chat_routes` beside the messages route; the existing events and cancel routes serve it because they look jobs up by id and owner.)

- [ ] **Step 16: Run them to verify they pass**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat -v`
Expected: OK.

- [ ] **Step 17: Commit**

```bash
git add mem-mcp/templates/prompts/chat/compact-system.md mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/tests/test_chat.py
git commit -m "feat(chat): compact the conversation into a summary marker"
```

---

### Task 6: Compact UI

**Files:**
- Modify: `mem-mcp/templates/chat_tab.html`, `chat.js`, `chat.css`
- Test: `mem-mcp/tests/test_chat.py` (`FrontendTests`)

**Interfaces:**
- Consumes: `POST /api/chat/compact`, the `compact-progress` and `summary` events (Task 5).
- Produces: `#chat-compact` button; marker messages `{role: "compact", content, at}`; `active.primedAt` re-primed on summary.

- [ ] **Step 1: Write the failing frontend pins**

In `FrontendTests`:

```python
def test_the_compact_controls_are_present(self):
    partial = _template("chat_tab.html")
    self.assertIn('id="chat-compact"', partial)
    source = _template("chat.js")
    for marker in ("chat/compact", "data.type === \"summary\"", "primedAt = localIsoString"):
        self.assertIn(marker, source)
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: FAIL - the button and markers do not exist.

- [ ] **Step 3: Implement the UI**

- `chat_tab.html`: `<button type="button" id="chat-compact" title="Summarize the conversation so far">⌁ Compact</button>` in the composer row before Send.
- `chat.js`:
  - `compactConversation()`: guards (`running || !active` return); pushes a pending system message `{role: "system", content: "Compacting…"}`; sets `running = {jobId: "", source: null, placeholder: pending, kind: "compact"}`; posts `chat/compact` with `{preset: active.model || modelSelect.value, messages: active.messages.map((m) => ({role: m.role, content: m.content, steps: (m.steps || []).map((s) => ({tool: s.tool, result: s.result}))}))}`; then `startStream(data.jobId, pending)`.
  - `handleEvent`: `compact-progress` -> `placeholder.content = "Compacting… (" + data.part + "/" + data.parts + ")"`, render; `summary` -> turn the placeholder into the marker: `placeholder.role = "compact"; placeholder.content = data.markdown; placeholder.at = Date.now();` and if `active`: `active.primedAt = localIsoString(new Date()); active.updatedAt = Date.now();`, save, render, `renderContextMeter()`.
  - `finishRun`: when `running.kind === "compact"` and the placeholder still has no summary (error/stop), drop the pending message instead of keeping "Compacting…".
  - `chatSend`'s history builder keeps `role: "compact"` markers (content only) so the server can slice at them: `m.role === "compact" || ((m.role === "user" || m.role === "assistant") && m.content)`.
  - `renderMessage`: `if (message.role === "compact")` return `<div class="chat-compact"><div class="chat-compact-head">⌁ Compacted</div><div class="markdown-body">${renderMarkdown(message.content)}</div></div>`.
  - `sentHistory`/estimate stay marker-aware (Task 4's `lastMarkerIndex`).
- `chat.css`: `.chat-compact` centered block with a distinct border/background; `.chat-compact-head` muted small caps.

- [ ] **Step 4: Run the frontend checks**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/chat_tab.html mem-mcp/templates/chat.js mem-mcp/templates/chat.css mem-mcp/tests/test_chat.py
git commit -m "feat(chat): compact button and summary marker in the chat window"
```

---

### Task 7: Tool-step display

**Files:**
- Modify: `mem-mcp/templates/chat.js`, `chat.css`
- Test: `mem-mcp/tests/test_chat.py` (`FrontendTests`)

**Interfaces:**
- Consumes: step objects `{tool, args, result}` (already streamed).
- Produces: step objects gain `open: boolean`; the toggle is `.chat-step-toggle` with `data-step` inside a `.chat-step` div; `chatRenderMessages` scrolls only when already near the bottom.

- [ ] **Step 1: Write the failing frontend pins**

In `FrontendTests`:

```python
def test_the_step_twisty_is_an_explicit_toggle(self):
    source = _template("chat.js")
    self.assertIn("chat-step-toggle", source)
    self.assertIn("data-step", source)
    self.assertIn("step.open", source)
    self.assertNotIn("<details", source)
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: FAIL - the source still renders `<details>`.

- [ ] **Step 3: Implement it**

- `renderMessage`: replace the details markup with

```js
const steps = (message.steps || []).map((step, index) =>
  '<div class="chat-step' + (step.open ? " open" : "") + '">' +
  '<button type="button" class="chat-step-toggle" data-step="' + index + '" aria-expanded="' + (!!step.open) + '">🔧 ' +
  chatEsc(step.tool) + stepArgsPreview(step.args) + "</button>" +
  '<pre class="chat-step-body"' + (step.open ? "" : " hidden") + ">" +
  chatEsc(chatStepBody(step)) + "</pre></div>").join("");
```

with `stepArgsPreview(args)` (short `key=value` pairs, escaped, max ~60 chars) and `chatStepBody(step)` = `JSON.stringify(step.args || {}, null, 2) + "\n\n" + String(step.result == null ? "" : step.result)`.
- One click delegate on `#chat-messages`: on `.chat-step-toggle`, read `data-step`, flip `step.open` on the owning message's step (the rendered list is `active.messages` 1:1 - `chatRenderMessages` calls `messages.map((message, index) => renderMessage(message, index))` and the assistant wrapper carries `data-message="<index>"`), toggle `hidden`/`aria-expanded`/the `open` class directly, and `saveConversations()` - no re-render, so nothing can collapse.
- `chatRenderMessages`: capture `const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;` before reassigning, and scroll only `if (atBottom)`.
- `chat.css`: `.chat-step-toggle` as a link-like button, `.chat-step-body` as the existing pre style, `.chat-step.open` unchanged visibility.

- [ ] **Step 4: Run the frontend checks**

Run: `cd mem-mcp && python3 -m unittest tests.test_chat.FrontendTests -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/chat.js mem-mcp/templates/chat.css mem-mcp/tests/test_chat.py
git commit -m "fix(chat): keep tool-step twisties open and show their bodies"
```

---

### Task 8: Documentation and full verification

**Files:**
- Modify: `docs/features.md` (the "Chat with your data" section), `docs/focused-tests.md`, `README.md:58`

- [ ] **Step 1: Update the docs**

- `docs/features.md`, chat section: document the primed clock (client-owned, refreshed only at compaction), tool rounds in history with caps, the meter (estimate vs server actuals), compaction (marker, transcript rules, folding, caps), and the step toggle.
- `docs/focused-tests.md`: add a `test_chat` entry (what it covers, dependency-light because mcp_tools and managers are imported lazily).
- `README.md:58`: `templates/ # Landing page, dashboard, chat and live frontends, prompt files`.

- [ ] **Step 2: Run the full documented suite**

Run from `mem-mcp/` the exact 33-module command from AGENTS.md "Focused Tests".
Expected: OK (if `test_docs_trees` fails, check whether it names a module you touched; a failure naming another session's module is theirs).

- [ ] **Step 3: Whitespace check**

Run: `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`
Expected: clean.

- [ ] **Step 4: Commit**

```bash
git add docs/features.md docs/focused-tests.md README.md
git commit -m "docs(chat): document context priming, the meter and compaction"
```
