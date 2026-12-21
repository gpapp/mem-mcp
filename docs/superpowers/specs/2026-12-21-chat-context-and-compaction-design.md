# Chat context: primed clock, tool-aware history, context meter and compaction

Date: 2026-12-21
Builds on: `2026-12-21-chat-with-data-design.md` (the chat tab)

## Intent

The chat tab works, but the model cannot hold a conversation: it is not told
the date or time, tool rounds vanish from history between turns, there is no
sign of how full the context is, and a long conversation has no way to
continue once it outgrows the window. This design fixes all four and makes the
tool-step display dependable.

The small model "losing context immediately" is not (only) the model: the
server's `sanitize_history` drops tool steps entirely, so after a tool round
the next turn literally cannot see what the tools returned. The fix is to
carry tool rounds into history, then give the user the tools to manage the
window (meter + compact).

## Goals

1. The system prompt carries the conversation's timestamp, and that line
   changes **only at compaction** so the prompt prefix stays byte-stable
   between turns (KV prefix-cache reuse).
2. Next-turn history carries each earlier tool round as a compact
   `tool → short result` entry, under the existing history budget.
3. The sidebar shows context usage: a live estimate with a bar against the
   context limit, plus the server-reported actuals of the last reply.
4. A **Compact** action summarizes the conversation into a marker message in
   the *same* conversation; the summary carries the conversation only (no
   timestamp, no system prompt), and older messages stop being sent.
5. Tool steps in the message list show their arguments and full result, and
   the twisty stays open across re-renders.

## Non-goals

- No server-side conversation store: conversations stay in `localStorage`.
- No exact tokenizer: counts are estimates (chars/3) plus the server's own
  `prompt_eval_count`/`eval_count` actuals.
- No change to the read-only tool allow-list, scope rules or presets.
- No automatic compaction: the user presses the button.

## Anti-goals (failures even if it "works")

- A clock line that changes every turn - it would defeat the prefix cache and
  make every request a full re-evaluation.
- A compaction that loses record ids, tool findings or the user's goal - it
  must be a handoff a fresh reader could continue from.
- The summary containing the timestamp or restating the system prompt: the
  system prompt is re-sent every turn and owns tools/date.

## Constraints

- The client is untrusted input: every new field is validated and bounded
  server-side (lengths, types, caps), like `sanitize_history` today.
- Prompt prose lives in `templates/prompts/` - the compaction prompt goes to
  `templates/prompts/chat/compact-system.md` (loaded with `load_prompt`).
- A new env knob must be wired: `MEM_CHAT_CONTEXT_TOKENS` in
  `.env.example`, `docker-compose.yml`, read in `chat_manager.py`, and
  `tests.test_env_wiring` must pass.
- The working tree is shared with another session: work on branch
  `2026-12-21-chat-context`; never touch foreign uncommitted edits.

## Approaches (decided with the user)

1. **Clock** - (a) a fresh timestamp on every request: rejected, it breaks
   the prefix cache; (b) appended to the system message, changing only at
   compaction: chosen.
2. **History** - (a) keep text-only history: rejected, it is the context-loss
   cause; (b) carry tool rounds as compact entries under the budget: chosen.
3. **Meter** - (a) client-side estimate only; (b) estimate plus the server's
   real counts: chosen.
4. **Compact** - first sketched as "summary re-inserted into a new chat"; the
   user clarified: the conversation stays in the window, a marker line is
   added, and the summary is shown there.

## Design

### 1. Primed clock

- A conversation gets `primedAt` (ISO 8601 string with offset) when created,
  and again whenever it is compacted.
- `POST /api/chat/messages` accepts an optional `contextTime` string. The
  server parses it (`datetime.fromisoformat`), formats it as
  `Current time: 2026-12-21 14:05 (UTC+01:00)` and appends it as the last line
  of `build_system_prompt(scope, context_time=...)`. An unparseable or
  absurdly long value is ignored (the line is simply omitted), never a 400.
- Because the client repeats the stored `primedAt` on every request, the
  system prompt is byte-identical across turns until the next compaction.
- The compaction transcript never includes this line.

### 2. Tool-aware history

- The browser stops slicing history to 8 turns and stops dropping steps: it
  sends `{role, content, steps: [{tool, result}]}` per stored message (args are
  not needed for next-turn context; the result is). The server owns the
  budget.
- `sanitize_history` folds steps into the assistant turn:
  - answer text capped at `MAX_HISTORY_CHARS` (4000) as today;
  - at most 3 steps per turn, newest kept, each result capped at 600 chars,
    rendered as `[Tool search_facts returned] <result>`;
  - the whole turn capped at `MAX_HISTORY_TURN_CHARS` (6000);
  - the total budget stays `MAX_HISTORY_TOTAL_CHARS` (12000): worst case the
    live loop already fills the 16332-token window with 4 tool rounds of
    6000-char results, so raising history would trade context loss for
    silent prompt truncation. Long conversations are compacted instead.
- The turns are still the newest 8 that fit (`MAX_HISTORY_TURNS` unchanged).
- The history entry for a compact marker (below) is a single user-role
  context message and counts as one turn. Summaries target 3000 chars (hard
  cap 4000, the per-turn cap), so the marker never gets truncated - the
  builder check flagged that a longer summary would be silently cut, which
  would be exactly the lost-goal failure this design must avoid.

### 3. Context meter

- New knob `MEM_CHAT_CONTEXT_TOKENS` (default 16332), read in
  `chat_manager.py` like `MEM_LIVE_CONTEXT_TOKENS` is in `live_notes.py`.
- `GET /api/chat/models` gains `contextTokens` and `overheadTokens` - the
  system prompt plus tool schemas estimated at chars/3 for an unscoped
  conversation.
- The sidebar shows, above the server-status widget: a bar, `~6.2k /
  16.3k tokens`, computed client-side as `overheadTokens + sum(message
  content + steps JSON chars)/3` for everything that would be sent (messages
  after the compact marker, or all of them), recomputed on conversation
  switch, send and every stream event.
- The server reports actuals: `common.get_llm_response(return_message=True)`
  adds `usage: {prompt_tokens, answer_tokens}` from the payload's
  `prompt_eval_count`/`eval_count`; `LLMCall` keeps the last round's usage;
  the chat job emits `{type: "usage", promptTokens, answerTokens}` before
  `answer`. The client shows `last: 6.1k in / 240 out` under the bar.

### 4. Compact

- Button `⌁ Compact` in the composer row (title: "Summarize the conversation
  so far"), disabled while a job runs, without an active conversation, or
  when there is nothing to compact.
- `POST /api/chat/compact` with `{preset, clientId, contextId, messages}`
  starts a job in the same `JOBS` store, streamed and cancelled through the
  existing `/api/chat/jobs/{id}/events` and `.../cancel`. There is no separate
  `summary` field: the client sends its stored messages as they are, and the
  server slices at the **last** compact marker itself (deriving the previous
  summary from that marker's content) - so the earlier context can neither be
  dropped nor sent twice, and the slicing is server-owned and testable.
- Messages are the stored chat messages (`role`, `content`, `steps`),
  sanitized and bounded server-side. The compact endpoint gets its own,
  larger bounds than next-turn history (`MAX_COMPACT_MESSAGES = 400`,
  `MAX_COMPACT_TOTAL_CHARS = 200000`), because compaction exists precisely
  for conversations that no longer fit the history budget; over the cap the
  oldest messages are dropped first (the summary carries the older past) and
  the job reports what was dropped.
- The job builds the transcript itself: user and assistant text, tool lines
  with up to 8 steps per message and each result capped at 1500 chars (vs 600
  in next-turn history - a finding must survive compaction, a raw dump need
  not), and the previous summary (if any) as context; no timestamp, no
  system prompt. It folds the transcript in chunks under the context
  budget: chunk 1 + prompt -> summary 1, summary 1 + chunk 2 -> summary 2, ...
  emitting `{type: "compact-progress", part, parts}` per chunk and finally
  `{type: "summary", markdown}` then `done`.
- The summary prompt is `templates/prompts/chat/compact-system.md`; the user
  prompt (built in code) states the target length - 3000 characters - in
  words (like `build_compaction_prompt`) and asks for: the user's goal,
  established facts with record ids, tool findings, decisions, open questions
  and what was being discussed last.
- The client stores the result as a marker message `{role: "compact",
  content: summary, at}` appended to the conversation, sets
  `conversation.primedAt = now`, and re-renders. The marker renders as a
  centered system-style block `⌁ Compacted <time>` with the summary below it.
- From then on, history starts at the **last** compact marker: the marker
  itself is sent as `[Context from earlier in this conversation, compacted]\n
  <summary>` (one user-role turn) followed by the messages after it. A second
  compact folds the old summary plus newer messages into a new marker; only
  the last marker matters for sending, but all markers stay visible.
- Old messages are not deleted from the view (the user's explicit choice):
  the marker line is what separates "shown" from "sent", and the meter makes
  the difference visible.

### 5. Tool-step display

- Replace the native `<details>` with an explicit toggle:
  `<button class="chat-step-toggle" aria-expanded>` + a `<pre>` shown/hidden by
  a class. Each step object carries its own `open` flag, so re-rendering the
  message list preserves what the user opened (and it survives reloads).
- The toggle line shows `🔧 <tool> <args preview>`; the body shows the
  formatted args and the full (capped) result.
- `chatRenderMessages` only auto-scrolls when the view is already near the
  bottom, so opening a twisty mid-conversation does not jump the view.

### 6. Wiring, docs and tests

- `gui.py`: nothing new - `register_chat_routes` already takes the app.
- `.env.example` + `docker-compose.yml`: `MEM_CHAT_CONTEXT_TOKENS` beside the
  other context knobs, with the keep-in-step comment.
- `docs/features.md`: update the chat section (clock, history with tool
  rounds, meter, compact, twisty).
- `tests/test_chat.py`: clock line (present/absent/garbage), history folding
  and budget, compact transcript (no timestamp, tool lines kept, previous
  summary included), chunk folding with a fake LLM, usage event, models
  payload context fields, route validation for the new fields.
- `tests.test_env_wiring` for the knob; `node --check` for the JS as today.

## What is left to the builder

- The exact meter visuals and compact button placement details.
- Summary prompt wording (must be reviewed for the anti-goals).
- The per-chunk size used by folding (start from `MEM_CHAT_CONTEXT_TOKENS`
  minus the prompt and answer reserve).
