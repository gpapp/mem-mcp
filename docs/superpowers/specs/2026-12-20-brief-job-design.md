# Brief as a scoped, tool-using job with live status

**Status:** approved and shipped
**Date:** 2026-12-20

## Intent and why

The meeting-prep brief today is one synchronous request that dumps the whole
engagement into a single prompt: every scoped fact, the last 8 diary entries,
every open action. It asks the model once to polish a pre-rendered summary, and
the HTTP response is the only progress signal. That has two costs:

- the prompt grows with everything ever recorded about the client/project, so
  the model gets a wall of stale facts instead of what matters before the
  meeting; and
- the model cannot fetch anything it was not handed (an older meeting, a
  specific fact), and the reader sees nothing happening for up to minutes while
  the large model works.

The user wants the brief to orient around **recent history** (diary entries
from the last two months at most, plus the facts attached to those entries),
to **let the model look things up** with tools, and to **show the user what
the model is doing as it happens** (gathering events and facts, performing
lookups, continuing).

## Goals

- The brief's default material is the diary entries dated within the last
  `MEM_BRIEF_WINDOW_DAYS` (default 60) for the engagement, newest first, capped
  by the existing meeting limit, plus only the facts those entries mention
  (attached facts), plus the scope's open actions.
- The model can call tools to fetch information beyond that window: older
  diary entries, fact lookups within the engagement, action items and the
  stakeholder roster. Tool calls go through the existing `LLMCall` harness
  (append-only history, honored calls, logged rounds with a conversation id).
- The dashboard shows the brief's live status in the modal - which phase the
  job is in (gathering material, writing, performing a lookup, continuing) -
  updated from server-side events as the job progresses, not by polling.
- Everything is constrained to the engagement the user asked about: a lookup
  can never return a record outside that client/project or outside the user's
  vault.

## Non-goals

- Token-by-token streaming of the note text into the modal.
- Writes of any kind (the brief stays a read; nothing is extracted or
  classified).
- Cross-client or cross-project lookups.
- Migrating other direct `get_llm_response` call sites onto the harness.
- Replacing the plain-text degraded fallback: a model failure still produces
  the rendered summary and is marked degraded.

## Anti-goals

- A tool result returning a record the user cannot read - one outside the scoped
  client/project or not owned/shared with the user. Records shared with the
  user are in scope exactly as they already are in the brief's material (the
  allowed-id set comes from `db_client_items` / `db_context_items`, which
  include them read-only).
- The modal showing a status that is not what the job is doing (a fabricated
  spinner, a polled stale phase).
- Blocking an open recording: an LLM call must never run while a recording
  socket is open (the live-audio priority gate stays absolute).
- Rewriting an earlier message in the harness conversation (it would break the
  server's prefix cache and the append-only contract).

## Constraints

- **The Brief panel is a read someone reads in a corridor**: a model failure
  degrades to the plain brief, never a 503.
- **Audio priority**: the whole brief build runs through the existing
  live-priority gate (`LIVE_GATE`) as one guarded unit. While a recording is
  open the job waits at the gate (announcing phase `waiting`: "Waiting for the
  recording to finish…") and resumes when the gate releases. If a recording
  starts *during* the build, the gate cancels it (the same
  `register_llm_cancel` hook live notes use); the job catches the cancellation,
  announces `waiting` and redoes the build from fresh state once the recording
  ends - it never degrades because of a recording. The brief registers exactly
  one hook for the whole build (the model call and its tool calls are nested
  inside it, not guarded separately): a nested registration would let the inner
  guard swallow the cancellation and leave the outer hook consumed, so a second
  recording would not pause the build. Because a note job may hold a cancel
  hook at the same time, the gate's single per-user callback is a list (each
  registration clears only its own entry on exit; `begin_recording` invokes and
  clears all of them).
- **Exact prefix caching**: the harness conversation is append-only; tools and
  system prompt are identical across rounds, so llama.cpp/llama-swap can reuse
  the prefix across tool rounds.
- **SSE-only live state**: phases and the final result arrive on the existing
  `/api/events` stream; there is no phase polling endpoint. A reconnect resyncs
  with a plain GET.
- **Knobs must be wired everywhere**: new `MEM_BRIEF_*` knobs go in
  `.env.example`, `docker-compose.yml`'s `environment:` block and
  `docs/critical-config.md` (env-wiring test derives the set).
- **Tests are dependency-light** (fake callbacks, no DB driver);
  `tests/test_briefing.py` reads `brief_manager.py` as source text, so source
  pins read the source string.
- Python 3.11 and 3.14 both compile.
- The existing route decorators `@web_app.get("/api/clients/{client_id}/brief")`
  and `@web_app.get("/api/contexts/{context_id}/brief")` remain (tests pin
  them), as do the brief's existing `LLMCall` literal kwargs
  (`system=`, `model=BRIEF_MODEL`, `base_url=LARGE_LLM_URL`,
  `timeout=BRIEF_TIMEOUT`, `num_predict=BRIEF_MAX_TOKENS`, `label="brief"`).

## Approaches

- **A - Async job + SSE (chosen).** The route starts (or joins) a background
  brief job keyed by `(user, kind, scope)`; the job renders the material,
  runs the tool-using model call, and announces phases on the existing event
  stream. A GET on the same scope returns the current state for resync. Cost:
  a small job registry and a frontend event handler - both patterns already
  exist for live notes and the roster/backup jobs.
- **B - Synchronous GET + a status endpoint the modal polls.** Simpler server
  side, but brings polling back for a live-status feature and adds a second
  status channel. Rejected: inconsistent with the SSE-only live-state rule, and
  a synchronous request cannot survive an SSE reconnect or a long tool loop.
- **C - Stream model tokens over a new SSE stream.** Would show text as it is
  generated, but the user asked for phase status, the harness has no token
  streaming, and the prompt keeps growing. Rejected.

## What the human partner decided

- The shape is **job + SSE** (the live-notes pattern: background job, SSE
  events, GET resync).
- The brief's material is recent diary entries (max 2 months) plus the facts
  attached to them, not the whole engagement.
- The model may make tool calls to fetch other information.
- The status shown on screen must stay in sync with what the model is doing,
  e.g. "Processing events and facts", "Performing lookups", "Continuing".
- **If a recording starts while the brief runs, it pauses and resumes**: the
  in-flight call is cancelled at the gate, the modal shows "Waiting for the
  recording to finish…", and the brief redoes that call when the recording ends.
- **`GET /api/.../brief` becomes the job-state read** (200 result / 202 running
  job / 404 nothing); `POST` on the same paths starts or joins a job. The two
  agent skills (`skills/vault-orientation.md`, `skills/meeting-prep.md`) and
  `docs/features.md` are updated to describe the POST-then-GET flow.

## How it works

### 1. Material window (`brief_manager.db_build_brief`)

The scope is read exactly as today (`db_client_items` / `db_context_items`),
which already returns the in-scope diary rows and facts. From that:

- **Diary entries**: rows whose `date` is on or after `UTC today -
  MEM_BRIEF_WINDOW_DAYS` (default 60), newest first, through the existing
  `_trim_entries(..., BRIEF_MEETING_LIMIT)` (default 8, `MEM_BRIEF_MEETINGS`).
- **Attached facts**: facts mentioned by those in-window entries, newest
  first, capped by `MEM_BRIEF_FACTS` (default 40). They are read with one
  Cypher query over the `(:DiaryEntry)-[:MENTIONS]->(:Fact)` edge
  (`d.id IN $ids`, `userId` on both), projected to id/name/text/category/
  timestamp. The facts attached to older entries are *not* included; the
  model can fetch them with tools.
- **Open actions**: unchanged (`db_list_action_items(status="open")`,
  described as today) - they are current commitments, not history.
- `briefing.summarise`/`gaps`/`render` continue to build the fallback from
  this material; the prompt names the material window start date.

### 2. Tools (`brief_manager` runner, schemas in `briefing.brief_tools()`)

The model gets read-only, scope-bound tools:

| tool | input | returns |
|---|---|---|
| `search_facts` | `query`, optional `after`/`before` (ISO dates) | up to 5 in-scope facts matching (`db_search_memories`), formatted |
| `get_fact` | `id` | one in-scope fact with its text (and fact body when available) |
| `search_diary` | `query`, optional `after`/`before` | up to 5 in-scope diary entries matching (`db_search_diary`), formatted |
| `get_diary_entry` | `id` | one in-scope diary entry (date, name, text) |
| `list_action_items` | optional `status` (`open` default, `all`, `closed`) | in-scope action items |
| `stakeholder_roster` | none | the scope's roster (`db_stakeholder_roster`) |

- **Scope containment**: the runner closes over `user_id`, the client/project
  ids and names, and the id sets of every diary entry and fact in the scope.
  Searches pass the client/context names for ranking (they prioritise, never
  filter) and the runner drops any result whose id is not in the scope set
  before formatting. `get_fact`/`get_diary_entry` reject ids outside the scope
  with an error string. Roster and actions are called with the scope ids.
- **Errors**: an unknown tool, a bad argument or a rejected id returns an
  error string to the model; the tool never raises out of the loop.
- **Size**: each tool result is truncated at a module constant
  (`BRIEF_TOOL_RESULT_CHARS`, 4000) with a note that it was cut.
- **Rounds**: the harness `max_rounds=BRIEF_TOOL_ROUNDS` (default 4) bounds
  the loop; the LLMCall keeps its literal kwargs and adds `tools=`,
  `run_tool=`, `max_rounds=`.
- `briefing.SYSTEM_PROMPT` changes from "use ONLY the material supplied" to
  "use only the material supplied and the results of your lookup tools", and
  `build_prompt` names the window start date and says lookups are available
  for older material. The output contract is unchanged: the model's answer is
  Markdown, polished through `briefing.polish(reply, fallback)`; no
  `response_format` is sent.
- **Gate around the whole build** (builder check): the scoped
  `db_search_memories` / `db_search_diary` tools can themselves make an
  internal LLM call (query rewrite) or embedding call, so the one gate
  registration wraps the main model call *and* every tool call; a recording
  cancels the whole build instead of being noticed only at the next call
  boundary.
- **Layering**: the job registry, the gate wait/cancel hook and the SSE
  announcement live in an `api/` module (`api/brief_jobs.py`, or an existing
  api module if smaller); `domain/brief_manager.py` stays pure and takes the
  hook and `on_phase` as injected callables, importing nothing from `api/`.

### 3. Phases and SSE

Phases (sent on the existing `/api/events` stream as event `brief_job`, via
`publish_db_event(user_id, "brief_job", payload)`, fire-and-forget from the
job - the live-notes announce pattern):

| phase | dashboard status text |
|---|---|
| `gathering` | Processing events and facts… |
| `writing` | Writing the brief… |
| `waiting` | Waiting for the recording to finish… |
| `looking_up` | Performing lookups… (`detail` names the tool/query) |
| `continuing` | Continuing… |
| `done` | (status hidden on success; degraded note shown when degraded) |

`db_build_brief` gains an optional `on_phase(phase, detail="")` callback (and
`rounds`), called by the job as it moves: after scope resolution (`gathering`),
before the model call (`writing`), at each tool call (`looking_up` with the
tool name and a short argument), after each tool result (`continuing`, with
the round count), and when finished. The sync (non-job) path passes none.

### 4. Job registry and routes

- `_BRIEF_JOBS: dict[(user_id, kind, scope_id), job]` in `api/brief_jobs.py`, a
  module lock, bounded pruning of finished entries (max 64). A job dict
  carries an id (`uuid4`), scope identifiers, status (`queued|running|done|
  error`), phase, detail, rounds, degraded, error, timestamps, the final
  result, and the asyncio task. Its public payload is what events and 202
  responses carry; a done job's payload includes the result markdown.
- `POST /api/clients/{client_id}/brief` and
  `POST /api/contexts/{context_id}/brief` (params as today, `refresh=1` bypasses
  the cached result) start a job or join the one already running for the same
  scope. If a fresh cached brief exists and `refresh` is not set, they return
  200 with that result (no job). Otherwise 202 with the job payload (`jobId`,
  `status`, `phase`, `detail`, ...).
- `GET` on the same two paths is the state read for resync and for agents: 200
  with the fresh cached/finished result (`{markdown, degraded, scope, name,
  cached:true}` or the finished job's result), 202 with the running job
  payload, or 404 when there is neither. It never starts work and never polls a
  phase (the 202 payload is a snapshot; live updates arrive by SSE). The two
  agent skills and `docs/features.md` are updated to the POST-then-GET flow
  (an agent POSTs to start, then GETs until 200 or 404).
- The job runs `_guarded(job, lambda: db_build_brief(..., force=True,
  on_phase=...))` with `gate_hook=None` (one gate registration for the whole
  build, see the audio-priority constraint); on success the result is cached
  under the fingerprint read at the start (as
  today), the job is marked `done` and the result event is announced. A model
  failure still yields the degraded fallback, cached under that fingerprint as
  today (reopening shows the plain brief, not another 300 s attempt) and the
  job finishes `done` degraded. An unexpected exception marks the job `error`
  with its message, caches nothing, and the modal shows the error text.
- The whole build runs under one gate registration: the job waits on the
  live-priority gate when a recording is open (phase `waiting`), then proceeds
  when the gate releases. If a recording starts mid-build the gate invokes the
  job's cancel hook (`register_llm_cancel`, as live notes do at
  `live_manager.py:3861-3869`); the job catches the cancellation, announces
  `waiting`, waits until the recording ends and redoes the build from fresh
  state (never a half-mutated LLM conversation). The job never reports degraded
  or error because of a recording. `LivePriorityGate` (`api/live_notes.py:1793`)
  holds one cancel callback per user today; it becomes a small set keyed per
  registration (register returns/accepts a token, clear removes only its own,
  `begin_recording` invokes and clears all) so a brief and a note job can be in
  flight together without one overwriting the other's hook.

### 5. Dashboard

- `#scope-brief-modal` gains `#scope-brief-status` above `#scope-brief-body`.
  `showScopeBrief` POSTs to the brief route and renders from the response: a
  200 renders immediately (cached); a 202 shows the status line and waits for
  SSE.
- `initSSE()` registers `brief_job`: `onBriefJobEvent(data)` ignores events
  for other scopes, updates the status text from the phase (and `detail` for
  lookups), and on `done` renders the markdown with `marked.parse` plus the
  degraded note. On SSE reconnect an open modal resyncs with the GET state.
- Closing the modal stops only the display - the job finishes so the result is
  cached.

### 6. Knobs

`MEM_BRIEF_WINDOW_DAYS` (60), `MEM_BRIEF_TOOL_ROUNDS` (4), `MEM_BRIEF_FACTS`
(40) - each in `.env.example`, `docker-compose.yml` and
`docs/critical-config.md`. `MEM_BRIEF_TIMEOUT` (300 s, per model call) and
`MEM_BRIEF_MEETINGS` (8) keep their meaning.

## Builder-check dispositions

- Cache/fingerprint timing, error vs degraded caching: answered in section 4.
- Scope set for tool filtering (shared records included): answered in
  Anti-goals.
- Output contract wording (Markdown through `polish`, no JSON/`response_format`):
  corrected in section 2.
- Gate coverage of tool-internal LLM calls, and layering (domain module takes
  injected hooks): answered in section 2.
- Open (human partner) - answered: pause and resume on a recording; `GET`
  becomes the job-state read and the skills/docs follow it.

## What is left to the builder

- Exact payload field names and the job pruning bound.
- The precise formatting of each tool result and how the fact body is added.
- `LivePriorityGate`'s cancel callback list: API for per-call registration and
  clearing, with tests that two registered hooks are both invoked and one
  clear does not remove the other's.
- Tests: material window and attached-facts query; each tool (scope filter,
  unknown tool/args, truncation); phases fired in order through `on_phase`;
  the job registry (start, join, prune, error, degrade); routes (200 cached /
  202 job / GET snapshot); pause/resume on a recording starting mid-call (the
  call is redone, not degraded); the dashboard (POST, SSE handler, status text
  per phase, degraded note); source pins for the new knobs in `.env.example`
  and the compose environment block (`tests.test_env_wiring`), and
  `docs/critical-config.md`.
