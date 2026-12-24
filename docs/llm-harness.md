# LLM Harness

The generic conversation owner for every LLM call: `LLMCall` in
`mem-mcp/src/mem_mcp/core/llm_harness.py`. One instance per logical call; it
owns the messages, the tools, the multi-turn loop and the logging, and drives
the single transport `common.get_llm_response` (which stays the only chat choke
point - providers, timeouts and embeddings are untouched).

The module is dependency-light: the standard library plus `common`.

## What `LLMCall` owns

Construction takes the whole call surface:

| Argument | Meaning |
|---|---|
| `prompt` | the initial user prompt (always the last seed message) |
| `system` | the system message, omitted from the seed when empty |
| `model`, `base_url` | the endpoint for this call |
| `provider`, `api_key` | optional OpenAI-compatible provider/key; forwarded only when set (otherwise the wrapper's URL auto-detection applies) |
| `closed_label`, `speed`, `exact`, `irreversible`, `task` | per-call wrapper routing directives; forwarded only when set/truthy. Tools, multi-turn history and long prompts are detected by the wrapper automatically |
| `options` | per-call Ollama options; `run(sampling)` merges over them, sampling winning |
| `num_predict` | output cap (`0` = the model's own limit) |
| `timeout` | optional read budget; forwarded only when not `None` |
| `tools` | OpenAI-shaped function schemas; omitted from the request when empty |
| `run_tool` | the executor `(name, args)` - sync or async |
| `refresh_prompt` | returns the rebuilt prompt after a tool round (see the prefix rule) |
| `parse` | applied to the final content before it is returned |
| `response_format` | native JSON-schema mode, forwarded as `format` |
| `history_seed` | prior turns inserted after the system message, before the prompt |
| `label` | the stats-line label (`live_note <id> wN/M`, `brief`, ...) |
| `max_rounds` | extra tool rounds allowed after the first call |
| `raise_tool_errors` | exception types a tool may raise that must stop the round |
| `conversation_id` | supplied only by a test; otherwise generated |

The seed is kept separately (`_seed`) from the live conversation
(`messages`), and every message dict is copied - from `history_seed` into the
seed and from the seed into `messages`. A caller's cached history is never
mutated by a run.

## The prefix rule

**The prefix is invariable: the harness never rewrites an earlier message.**
The deployment runs llama.cpp behind llama-swap, which reuses a KV cache only
when the request prefix is byte-identical. Two operations follow from that:

- After a tool round the assistant turn carrying `tool_calls` and one `tool`
  message per call are **appended** in order. The earlier messages stay
  byte-identical, so the next round re-sends the same prefix plus a suffix.
- Refreshed state is **appended as a new user message**, never substituted
  into the first prompt. `refresh_prompt` returns the rebuilt prompt; the
  harness appends it only when it is a non-empty string. Because it is an
  addition rather than a replacement, its text must say it supersedes the
  prompt it follows - the live-note refresh does exactly that.

## The conversation id

`conversation_id = uuid.uuid4().hex` at construction (or the value passed in),
and it is **one id per logical call, shared across retries**: `reset()` keeps
it and `run()` never regenerates it. It is forwarded to
`get_llm_response(conversation_id=...)`, which writes it as a field on the
existing `llm_stats` line - never as a second line, so one call still produces
one stats line. The field is absent (not empty) when no caller passed an id, so
every pre-harness call site's line is unchanged. Grep the id to collect an LLM
call and all of its tool rounds together.

## The tool loop

`run(sampling=None)` calls the transport with `history=list(self.messages)`
and `return_message=True`, then:

- **A tool call the model made is honored.** With tool calls present, a runner
  wired and rounds left, it appends the assistant turn (content plus
  `tool_calls`), runs each call, appends each result as a `tool` message,
  optionally appends the refreshed prompt, and asks again.
- **Or it is reported, never silently dropped.** When calls arrive but cannot
  run (round cap reached, or no tool runner), an INFO line says why and how
  many, and the last content is returned.
- **The loop is bounded.** `max_rounds` is *extra* rounds after the first
  call (`range(rounds + 1)`, mirroring the old `_turns`); on the cap the last
  content is returned rather than looping on a model that keeps asking.
- **The final content goes through `parse`** when one was given, and is
  returned as a string.

`_run_tool_call` renders one call's result for the model:

- `arguments` as a JSON string are decoded; an invalid string is **reported**
  as `"<name>: the arguments were not valid JSON"`, not raised. A dict is used
  as-is; anything else becomes `{}`.
- The runner may be sync or async (the result is awaited when awaitable).
- A tool that raises an unexpected exception is **reported** as
  `"<name> failed: <exc>"` with a WARNING; only the `raise_tool_errors` types
  re-raise, and cancellation (`CancelledError`, not an `Exception`) always
  propagates.
- A non-string result is `str()`-coerced before it is logged and returned.

## The tool-round log

One INFO line per executed call, on the `mem.llm` logger, keeping the original
shape plus the id:

```
tool <name> args=<json> response=<n> chars: <body> conversation=<id>
```

The arguments are JSON (200 characters, then `...`), the body is capped at
500 characters while `response=<n>` always states the true size - a tool
response can be a whole fact body, so the line keeps the head and the real
length. `_log_tool` writes it for both a successful call and a reported bad
argument; a raising tool is logged by the caller's warning instead.

## `reset()` and retries

`reset()` restores `messages` to an exact copy of the seed; the conversation id
is kept. That is the retry primitive: a caller that wants to retry a degenerate
decode does

```python
for attempt, sampling in enumerate((LIVE_SAMPLING, LIVE_SAMPLING_RETRY)):
    call.reset()               # same seed, same id
    answer = await call.run(sampling)
```

A retry therefore judges the same conversation again instead of inheriting the
failed attempt's tool turns, and its log lines still carry the id of the call it
replaces. The retry policy itself (which failures are retried, once) stays with
the caller - the harness only guarantees the conversation is restored exactly.

## Migration status

The harness is adopted one module at a time; old helpers coexist during the
migration.

- **Done:** live notes (`api/live_manager.py`, `_call_live_llm` - the tool loop,
  the retry via `reset()`, the appended refresh) and the brief
  (`domain/brief_manager.py`, a tool-using multi-round call - `tools=`,
  `run_tool=`, `max_rounds=` - with an optional `MEM_BRIEF_TIMEOUT`).
- **Remaining, by module:** the call sites that still call
  `get_llm_response` directly - `common.get_extraction_response`, `api/gui.py`,
  `api/mcp_tools.py`, `domain/diary_manager.py`, `domain/client_manager.py`,
  `domain/fact_manager.py`, `domain/migrate_client_context.py`. A call with no
  tools is simply a single-round harness call, so each is a small migration
  with its own tests.

Tests: `mem-mcp/tests/test_llm_harness.py` pins the core contract
(`LLMCallCoreTests`: message order, forwarded settings, generated id, copied
seed, parse hook, `reset()`) and the loop (`LLMCallToolLoopTests`: bad JSON,
raising tools, `raise_tool_errors`, round cap, appended refresh, prefix
stability). Run it with
`cd mem-mcp && python3 -m unittest tests.test_llm_harness -v`. The migrated
call sites are pinned by `tests.test_live_notes`/`tests.test_live_transcript`
and `tests.test_briefing`.
