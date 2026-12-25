# Task History

Completed work, newest first. Open work lives in `tasks.md`; the convention is
recorded in `AGENTS.md` (Task Tracking).

---

# GUI layout: merged filter sidebars, client scope fill/brief split, tab & selection history

**Why.** The memories collapsible filter hid the memories list itself with it,
the diary's separate list column was the last remnant of a three-column rail,
the client scope panel was capped at 320px instead of using the screen, and
browser Back/Forward only worked for followed record links — not main tab
switches or content selections. Built on branch `gui-layout-sidebars-brief-split`
(base `15f14c4`) over six code commits plus the docs commit `document sidebar
layout, brief split, and tab/selection history`: `e58504a` (memories filter
sidebar), `a27b6bf` (diary merged sidebar), `3a99ec1` (client scope panel fill
+ 50/50 brief split), `9298dc5` (22-key snapshot + hash vocabulary), `1375187`
(push history for tabs/selections), `716b02e` (restore all hash destinations).

**What shipped.**
- **Memories**: categories and `#alphabet-filter` share one
  `.memories-sidebar` (`#memories-filters`); the twistie in the list header
  hides only that sidebar, leaving search, sort and `#memories-list` visible.
  Collapse selectors target only `#page-memories.panel-collapsed
  .memories-sidebar`. `search-active` suppression is gone.
- **Diary**: one `.diary-sidebar` (340px) holds the collapsible calendar pager
  and month grid above the entries header, search box and `#diary-dates-list`;
  `.diary-list-col` is removed from markup, CSS and tests. Collapse hides only
  `.diary-month-pager`/`.diary-month-dates`. `DiarySidebarTests` replaces
  `DiaryColumnOrderTests`; on mobile the single sidebar is bounded (`60vh`,
  scrollable) with `order: 1` then `.diary-main` `order: 2`.
- **Clients**: `.clients-main` is a non-scrolling flex column, `#client-detail`
  and the items tab panel fill it, `.scope-items-panel.open` loses the 320px
  cap and is a flex column. Brief markup lives in `.scope-brief-block` with
  CSS-class `.scope-brief-status`/`.scope-brief-body` sizing and the tabs/panes
  in `.scope-tabs-panes`. `renderBriefResult` adds `has-brief` (cleared by a
  new brief or panel rebuild), giving brief and tabs/panes stacked `flex: 1 1
  50%` halves that scroll independently; mobile rules release every fixed
  height back to auto.
- **History**: `parseNavHash`/`_canonicalViewHash` understand `#record/...`,
  `#client/...`, `#context/...`, `#live/<id>[/<tab>]`, `#tab/<tab>` and live/
  Service sub-tab forms; `captureSessionState`/`applySessionState` now carry 22
  keys (`selectedClientId`/`selectedContextId` declared in `core.js`). One
  muted `pushViewHistory()` writer is called from `switchTab`, `selectFact`,
  `selectDiaryEntry`, `selectClient`, `selectContext`, user
  `openLiveTranscription`, `switchLiveTab` and `switchServiceTab`; composite
  actions (`showFactInMemories`, `startFactEditById`, `goToDiaryDate`,
  `jumpToMemory`, `handleNavClick`, graph diary row) mute then push once.
  `openInGraph` is normal tab navigation: it calls `switchTab('graph')` unmuted
  and pushes once through that path. `restoreHistoryState` awaits `loadClients()` / live session data
  and restores clients/projects/live/service muted.
- **Tests**: `test_mobile_layout.py` (`DiarySidebarTests`, `ScopePanelFillTests`,
  `CollapsiblePanelsTests` rewrite), `test_dashboard_history.py` (new push/
  restore/hash cases), `test_briefing.py` markup pins.
- **Docs**: `docs/features.md` (renamed section to "Browser History
  Navigation"; Dashboard Shell & Theme; Client Panel Navigation; Diary Screen
  Layout; Meeting-Prep Brief), `docs/focused-tests.md`, `AGENTS.md`,
  `README.md`, this entry.

**Verification.** From `mem-mcp`, the brief's run of `test_mobile_layout
test_dashboard_ia test_dashboard_split test_dashboard_theme
test_dashboard_history test_briefing test_roster test_docs_trees` ran 396 tests
with 2 failures — both known pre-existing on the base:
`tests.test_briefing.ManagerSourceTests.test_the_runner_filters_search_results_to_the_scope`
and `tests.test_roster.WiringTests.test_the_panel_fetches_the_roster` (plus
those suites' remaining tests pass). `node --check` clean on `core.js`,
`fact_pane.js`, `diary.js`, `clients.js`, `briefing_actions.js`, `live.js`,
`service_admin.js`, `graph.js`; `git -c core.whitespace=cr-at-eol,-blank-at-eof
diff --check` clean. The full AGENTS.md focused run (`MEM_SESSION_DIR` set)
ran **2501 tests**: failures `tests.test_briefing.ManagerSourceTests.test_the_runner_filters_search_results_to_the_scope`,
`tests.test_roster.WiringTests.test_the_panel_fetches_the_roster`, and errors
`tests.test_live_notes.NoteStorageTests.test_deleting_a_note_releases_its_segments_and_clears_the_link`
(with `httpx` absent) and `tests.test_decision_log` (module absent) — the same
four pre-existing failures on the base, not caused by this branch.

**The thing to rediscover later.** Collapse selectors must never target
`#memories-list` or `#diary-dates-list` (the filters hide, the records stay),
and history pushes must stay muted during restore, boot, load-time
auto-selection and async refreshers — an unmuted `switchTab`/`select*` inside
`restoreHistoryState` or `init()` pollutes Back/Forward; compatibility with
`captureSessionState`'s 22-key shape also means `selectedClientId`/
`selectedContextId` must be declared in `core.js` before `loadSessionState()`
runs, not in the later `clients.js`.

---

# Browser Back/Forward for followed record links

**Why.** The dashboard is a single-page app with no history handling, so
following a linked fact or diary mention and pressing Back left `/gui` for the
landing page. Only record-link navigation was in scope — menus, "Extract names",
scope chips, link editing and other action links were deliberately left out.

**What shipped.** Merged on `main` at `d9f95ae` (commits `e7db825`, `9375f05`,
`a1a4b59`, `d9f95ae`; spec `docs/superpowers/specs/2026-12-25-browser-history-navigation-design.md`,
plan `docs/superpowers/plans/2026-12-25-browser-history-navigation.md`).
- `templates/js/core.js`: one `captureSessionState()`/`applySessionState()`
  shape shared by localStorage and history (20 keys); `parseNavHash`,
  `recordHash`, `seedHistoryState` (initial `replaceState`), one delegated
  `handleNavClick` push point, and one `restoreHistoryState` path for
  `popstate`, `hashchange` and boot deep links. Restore also repaints the
  filter controls (category/letter/graph chips, client scope button, diary
  search panel), guards against stale restore generations and companion
  hashchange events, and cancels `jumpToMemory`'s deferred selection.
- `templates/js/fact_pane.js` and `diary.js`: the three `.link-content` badges
  carry `data-nav-kind`/`data-nav-id` instead of inline `onclick`;
  `jumpToMemory` exposes a cancellable `cancelPendingJump()` timer;
  `clearDiaryView()` handles restoring an entry with no selection.
- Docs: `docs/features.md` ("Record Link Navigation History"),
  `docs/focused-tests.md`, `AGENTS.md`, `README.md`.
- Tests: `tests/test_dashboard_history.py` (21 tests under a fake DOM in node,
  including source pins on the three-badge boundary and call-site pins for the
  restore renderers and pending-jump cancellation).

**Verification.** `python3 -m unittest -v tests.test_dashboard_history
tests.test_dashboard_split tests.test_dashboard_theme tests.test_dashboard_ia
tests.test_mobile_layout` → **276 tests OK**; `node --check` clean on the three
edited JS files; `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`
clean. The full AGENTS.md focused run (2485 tests) still has 6 pre-existing
drift failures outside this change (`test_live_notes.NoteStorageTests`,
`test_decision_log`, `test_briefing.ManagerSourceTests`,
`test_roster.WiringTests`, and two `test_docs_trees.DocTreeDriftTests` README
drift failures — the latter two fixed in this commit).

**The thing to rediscover later.** `jumpToMemory` clears the search/category/
letter filters and defers `selectFact` by 100 ms, so both the pushed snapshot
and the pending timer must be handled explicitly; restoring globals alone
leaves the filter chips visually stale. `_historyPopped` suppresses the
browser's companion `hashchange` after `popstate`, and the restore token keeps
a superseded hashchange restore from calling `replaceState` over the
authoritative popstate snapshot. `cancelLinkEdit`'s regenerated fact→fact badge
remains action-only outside the approved three-badge boundary.

---

# LLM inference: model-recommended sampling, server-owned context

**Why.** The chat context fix removed one client-side preset (`num_ctx`) but
left the rest of the request parameters overriding the models' recommended
settings: the app defaulted every Ollama call to `temperature: 0.0`, chat
pinned `0.2`, and the live `.env` set `MEM_LARGE_TEMPERATURE=0.2`/
`MEM_LARGE_TOP_P=0.95` over Strata's defaults. The QAT model's GGUF metadata
recommends `general.sampling.temp=1.0`, `top_p=0.95`, `top_k=64`; Strata's
`/props` `default_generation_settings` recommends `1.0/0.95/20`. The remaining
`num_ctx` caller (live pipeline) also still overrode the server window. And
`MEM_LARGE_REASONING_EFFORT` documented the OpenAI-style vocabulary while
Strata's qwen4 chat template accepts only `xhigh/high/low/off` and raises on
anything else.

**What shipped.**
- `common.py`: `_model_sampling_defaults()` reads Ollama `/api/show`
  `model_info.general.sampling.*` (temperature/top_p/top_k plus penalty keys
  when present), cached per `(url, model)`; `get_llm_response` sends those as
  the baseline, and keeps the greedy `temperature: 0.0` fallback only for a
  model with no recommendation (`granite3.3:2b`). Caller `options` still win
  (documented retry sampling). On the OpenAI/Strata path, temperature and top_p
  are omitted unless a caller option or `MEM_LARGE_TEMPERATURE`/
  `MEM_LARGE_TOP_P` sets them, so the server's recommended defaults apply.
  `_normalize_reasoning_effort()` maps legacy aliases (`none->off`,
  `minimal/medium->low`, `max->xhigh`) and drops unknown values so the
  template cannot 500; comments/docs now list the real vocabulary.
- `chat_manager.py`: both chat and compact calls drop `options={"temperature":
  0.2}`; the selected preset's model recommendations apply, and neither sends
  `num_ctx`.
- `live_pipeline.py` / `live_notes.py`: live calls drop `options={"num_ctx":
  LIVE_CONTEXT_TOKENS}`; `LIVE_CONTEXT_TOKENS` is a planning estimate only.
  `LIVE_SAMPLING` drops its pinned `temperature: 0.0` and keeps the repeat
  penalty guard; `LIVE_SAMPLING_RETRY` stays as the deliberate different decode.
  `EXTRACT_SAMPLING` likewise drops its pinned temperature and keeps the
  penalty; `EXTRACT_SAMPLING_RETRY` is unchanged.
- `.env`: commented out the explicit `MEM_LARGE_TEMPERATURE=0.2` /
  `MEM_LARGE_TOP_P=0.95` overrides so Strata's `default_generation_settings`
  apply. `.env.example`, `docker-compose.yml`, `AGENTS.md`,
  `docs/critical-config.md`, `docs/features.md`, `docs/live-notes.md`,
  `docs/chunking-embeddings-and-llm.md`, `docs/gotchas.md` and the
  `model_bench.py` docstring updated to the new semantics.
- Tests: `test_llm_reliability.py` got `RecommendedSamplingTests`, OpenAI
  sampling-default/knob/alias tests, and the fake client now intercepts
  `/api/show` without polluting `posts`/`client_timeouts`; `test_chat.py`,
  `test_live_notes.py` and `test_live_transcript.py` pin the absence of
  `num_ctx`/temperature overrides, and the live sampling contracts were
  updated.

**Verification.** `python3 -m py_compile` on every edited Python file;
`git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` clean; the full
focused suite ran **2638 tests, OK**, including `test_chat`,
`test_llm_reliability`, `test_live_notes`, `test_live_transcript`,
`test_env_wiring`, `test_model_bench` and `test_people_extraction`.

**The thing to rediscover later.** Ollama 0.40+ applies a GGUF's
`general.sampling.*` metadata when a request omits those fields, and exposes
the same metadata through `/api/show` (`model_info`); `granite3.3:2b` has no
such keys, which is why it is the only model kept on greedy `0.0`. Strata's
qwen4 template only accepts `xhigh/high/low/off` (default `high` when absent) —
the OpenAI-style `none/minimal/medium/max` names are mapped, not passed
through. The old `.env` temperature 0.2 was the only reason large calls were
not already at Strata's recommended 1.0.

---

# Chat: server-owned context window, skill learnings in the prompt

**Why.** Two gaps in the chat tab. First, `chat_manager` sent
`num_ctx=MEM_CHAT_CONTEXT_TOKENS` on every chat and compact call — one
client-side preset for every model, wrong for at least one server: the strata
endpoint (the `large` preset, OpenAI-compatible) runs 128K and the Ollama QAT
model (`small`, the default) runs 64K. Second, the chat could not learn any of
the eight exposed skills: skills are reachable only by MCP clients
(`find_skills` / `get_skill_workflow` / `skill://` resources), and the chat's
system prompt was the only surface it could learn from.

**What shipped.** The window is the server's now: neither `run_chat_job` nor
`run_compact_job` sends `num_ctx` (options are `{"temperature": 0.2}` only).
The OpenAI-compatible branch never carried `options` through at all, and
Ollama falls back to its own configured context when the field is omitted — so
a 128K server and a 64K one each get their own window without a client-side
preset. `CHAT_CONTEXT_TOKENS` survives as a planning estimate only: it budgets
the compaction split and tops the meter, and its comment (and the `.env.example`
/ `docker-compose.yml` comments) now say so. `MEM_MERGE_CONTEXT_TOKENS` and
`MEM_LIVE_CONTEXT_TOKENS` still send `num_ctx` — their call sites are
unchanged, and the "must stay in step with `OLLAMA_CONTEXT_LENGTH`" comment
applies to those, not to chat.

The read-side skills' learnings are distilled into the system prompt as a
"The vault's records, and how to read them" block: the record kinds (facts,
diary `##` sections, live notes are ordinary `Notes` facts, a recording's raw
transcript is never searchable); query the index in short terms, not sentences,
and shorten a weak query rather than rephrasing it; an empty result is a wrong
query, not an empty vault — retry without the selected scope; a weak person
search falls back to the first name alone plus `get_fact_neighborhood`; hits
are leads — read the whole record before quoting it; say when nothing was
found, say when the vault contradicts the user, and never fill a gap from
general knowledge in a way that reads as vault content; and the gather orders
(engagement questions: timeline → roster → targeted searches, leading with
what changed; whole-vault questions: by question, one page). The write-side
skills (`memory-deduplication`, `process-transcription`, `process-directory`)
are MCP-agent workflows and stay out of the chat prompt. The clock line still
appends last.

Tests pin both contracts: the options assertion now requires the absence of
`num_ctx`, a new test pins the compact call the same way, and a new test pins
the prompt additions by substring. Docs updated: `docs/features.md` carries
"The window is the server's, per model; the meter is an estimate." plus a
distillation paragraph in "Chat with your data" and a cross-reference at the
end of "Skills System".

Verification: the full focused suite ran clean — 2631 tests, OK — including
`tests.test_chat` (88) and `tests.test_env_wiring`; `py_compile` on both
edited Python files; whitespace diff check clean. The code commit is `3b97bc8`
and this entry moved in the finishing commit.

The rediscovery-worthy detail: Ollama's `/api/show` `model_info`
`context_length` is the **trained** maximum (131072 for the QAT model), not
the configured runtime window — the runtime config is not queryable through
the Ollama API at all. That is why the fix omits `num_ctx` instead of reading
the server's setting: strata's `/v1/models` does expose `meta.n_ctx`, but
Ollama does not, so no universal per-model query exists.

---

# Dashboard redesign: shell, dark mode and the page IA

**Why.** The dashboard was still the tab-rail layout: eight tabs in one
horizontal bar, no dark mode, a status strip copied into four page rails,
heights derived from header chrome the shell had replaced, and
Clients/Setup/Service pages that had grown by accretion. The direction was
agreed 2026-12-22 in
`docs/superpowers/specs/2026-12-22-dashboard-redesign-design.md` and built over
sixteen plan tasks (`docs/superpowers/plans/2026-12-22-dashboard-redesign.md`)
on the `dashboard-redesign` branch.

**What shipped.** A tokenised stylesheet with a real dark theme (both blocks
define the same token set, no raw color outside them; the graph canvas re-reads
its palette on `themechange`). A new shell: one navigation DOM rendered as a
desktop sidebar or a mobile topbar plus bottom bar whose More button opens the
same sidebar as a drawer; pages sized in `dvh` against the shell, with
safe-area padding and the fixed bottom bar reserved on `#main`. One status
widget, mounted once in the sidebar footer instead of four rail copies. A
restyled component base and an inline SVG icon set replacing the emoji (one
Jinja macro for templates, one JS map for renderers). Chat moved onto the
shared tokens. Clients became master-detail with sharing, inline corrections
and shared-with-me in the detail pane; Setup regrouped into Connect/Access/
Skills sections; Service split into five sub-tabs (Users, Models, Backup,
Maintenance, Audit); Actions restyled on the component classes.

The close-out retired the dashboard-split fixture contract:
`tests/fixtures/dashboard_script_base.js` and its equality test are gone (the
JS was intentionally edited after the 2026-12-21 split), while the load-order,
header, asset-whitelist and Jinja guards stayed and two wiring guards were
added - every inline template handler must name a function declared in
`js/*.js`, and every id the JS queries must exist in the expanded markup, be
created by a script, or come from the documented runtime injector
(`chat_tab.html`), with parameter-only queries pinned by name. The
mobile-layout audit found nothing to re-add: the only assertions removed along
the way were tied to the deleted `.tabs` rail or to the reversed per-rail
widget placement, each replaced by an equivalent (or opposite) guard. The docs
(README, AGENTS.md, features, gotchas, focused tests, status widget,
critical config) describe the new shell.

**Verification.** Full focused suite (`MEM_REGISTRATION_ENABLED` neutralised):
`Ran 2527 tests / OK`; `node --check` on every dashboard js file and the
whitespace diff check clean. The last code commit is `98ef941` and this entry
moved in the finishing commit `dashboard: retire the split fixture and document
the redesign`.

---

# Monolith refactor: the dashboard.html split

**Why.** `templates/dashboard.html` had grown to 10,198 lines -- one inline
script holding every tab's JS -- so any change was read against all of it. The
monolith entry in `tasks.md` (agreed 2026-12-21, after chat) covered both
`gui.py` and `dashboard.html`; this is the dashboard half (the gui.py half is
below).

**What shipped.** `dashboard.html` is now a 99-line Jinja entry template:
`partials/*.html` hold the page sections and overlays, `dashboard.css` the
styles, and twelve ordered classic scripts in `js/` (`core.js`,
`status_ui.js`, `service_admin.js`, `clients.js`, `briefing_actions.js`,
`live.js`, `fact_pane.js`, `diary.js`, `corrections.js`, `dedup.js`,
`graph.js`, `sharing.js`) are loaded as `<script src>` and share one global
scope -- no ES modules, no bundler. Pure moves: every line of the original
inline script lives in exactly one js file, pinned by
`tests/test_dashboard_split.py` against a fixture committed from the base
commit and never edited. The load-time rule the split rests on: only
`core.js` runs executable top-level statements, and its load-time code
references only bindings it declares itself. Each js file opens with a
three-line index comment naming what it owns.

**Verification.** Full focused suite (`MEM_REGISTRATION_ENABLED` neutralised):
`Ran 2417 tests / OK`; `node --check` on all twelve js files and the whitespace
diff check clean. Built over eighteen plan tasks on the `dashboard-split`
branch; the last code commit is `4d6ec3d` and this entry moved in the finishing
commit `dashboard: finish the dashboard.html split - docs and coverage`.

---

# Monolith refactor: the gui.py split

**Why.** `api/gui.py` had grown to 5,343 lines and 128 routes -- app creation,
middleware, auth and every REST domain in one file -- so any change was read
against all of it. The monolith entry in `tasks.md` (agreed 2026-12-21, after
chat) covered both `gui.py` and `dashboard.html`; this is the gui.py half.

**What shipped.** `gui.py` is now the composition root (about 300 lines):
`web_app`, the Jinja `templates` environment, one `install_middleware(web_app)`
call, the fixed-order `include_router` calls, the `/`, `/gui`, favicon and
live-worklet page/assets, and a documented re-export facade. Routes live in
`routes_memories.py`, `routes_diary.py`, `routes_clients.py`,
`routes_registers.py`, `routes_graph.py`, `routes_sharing.py`,
`routes_admin.py`, `routes_backup.py` and `routes_live.py`; shared
infrastructure in `deps.py`, `auth.py` and `middleware.py`. Pure moves -- paths,
methods and response classes verbatim, no api module imports `gui.py` -- pinned
by `tests/test_route_table.py`: the 128-route (method, path) multiset plus
registration-order shadowing, read from source because the modules need
fastapi. `AGENTS.md`'s source layout lists the new api modules.

**Verification.** Full focused suite (`MEM_REGISTRATION_ENABLED` neutralised):
`Ran 2447 tests / OK`; `py_compile` and the whitespace diff check clean. Built
over sixteen plan tasks on the `monolith-refactor` branch; the last code commit
is `71a044f` and this entry moved in the finishing commit
`api: finish the gui.py split - docs and facade audit`.

---

# Chat with my data

**Why.** The dashboard only offered fixed registers; there was no way to ask the
vault a question in natural language and have it look things up across the read
tools. Chat adds a read-only agent, scoped to the client/project selected in the
sidebar, so the answer is grounded in the owner's own records.

**What shipped.** A Chat tab: `src/mem_mcp/api/chat_manager.py` (six read-only
tools - search facts/diary, diary listing, fact neighbourhood, roster, timeline -
with server-owned scope and only model-visible arguments; tiny/small/large
presets; history and tool-result caps; a cancellable SSE job loop that honours
the live-notes priority gate and clears only its own cancel hook; HTTP/SSE
routes), `core/call_context.py` (the in-process MCP user bridge, set by the job
and read by `mcp_tools._current_user`), `templates/chat_tab.html`, `chat.js`
(Markdown through marked, sanitised by DOMPurify) and `chat.css`,
`docs/features.md`, and `tests/test_chat.py` + `tests/test_call_context.py`.
The model never sees or sets client/context/limit/top_p and cannot reach a
mutating tool.

**Verification.** Focused suite (full AGENTS.md list plus the two chat suites,
with `MEM_REGISTRATION_ENABLED` neutralised) OK; chat alone 44 OK; `py_compile`,
`node --check templates/chat.js` and the whitespace diff check clean. Built over
nine plan tasks (`docs/superpowers/plans/2026-12-21-chat-with-data.md`), ending
at `abf9b25`; the final whole-branch review's fixes are in the commit that moved
this entry.

---

# Live note sections reconcile with transcript edits and deletions

**Why.** Editing or deleting a live transcript segment removed or changed the
reconstructed speech, but an incremental note update only received unnoted
blocks. A deletion with no remaining speech skipped the note job, so the old
note section stayed.

**What shipped.** `db_invalidate_transcript_segments` and `_refresh_transcript`
snapshot noted blocks they drop or rewrite into `:Transcription.reconstructedNoteChanges`
(`action` edited/removed); `db_get_transcript_note_changes`,
`db_append_transcript_note_changes` and `db_clear_transcript_note_changes` manage
it (also cleared when a note is deleted). Incremental note jobs include those
snapshots in the new `REMOVED OR EDITED SPEECH` prompt block, run even when no
unnoted blocks remain, and clear the snapshots only after a full successful
commit. System prompts direct the model to remove deleted sections and rewrite
edited ones; dashboard delete confirmation and `docs/live-notes.md` updated.
Tests cover prompt rendering, invalidation snapshots, correction-only jobs,
failed-commit retention, pause pipeline chaining and note-delete cleanup.
Shipped in `543e933` (focused `test_live_notes` + `test_live_transcript`: 471 OK).

---

# Live panel status moved fully off /status polling to SSE push

**Why.** The access log showed repeated `GET /api/live/transcriptions/{id}/status`
requests; live job/gate state should arrive as async SSE messages instead.

**What shipped.** `api/events` now sends an initial `live_gate_state` event on
connect; dashboard handles it, subscribes to it, removed all `/status` GET
polling (`scheduleLivePoll` no longer arms a timer; `settleLiveGate` relies on
push/waiter only), and reconnects resync active job state via the normal detail
read. Updated tests and `docs/live-notes.md`.

---


# Live notes background summarisation startup option

**Why.** With enough GPU headroom, live notes no longer need to unload models
for recording, and note summarisation can run asynchronously while recording
continues.

**What shipped.** Added startup option `MEM_LIVE_BACKGROUND_SUMMARIZE` (code
default 0; documented in `.env.example` + compose). In background mode
`LivePriorityGate` no longer cancels/bumps jobs on recording, `_still_current`
/ `_commit_note_window` use `blocks_work()`, jobs skip `_unload_live_model`
and `_unload_asr`, `_refresh_note` yields with `await asyncio.sleep(0)`
between windows, and `_run_note_job` leaves `recording` status alone. Live
REST detail/list/status expose `backgroundSummarize`; dashboard enables
Update now during recording and skips the audio-gate wait when enabled. Docs
updated: `docs/live-notes.md`, `AGENTS.md`, `README.md`,
`docs/critical-config.md`. Tests pin gate modes, skipped unload, status
exposure, dashboard flag and yield.

---


# Gemma-4 26B-A4B MoE regular vs MTP tested

**Why.** The operator asked to try gemma4:26b-a4b-it-q4_K_M and whether the
MTP build (or another prediction model) helps.

**What shipped.** Pulled and benched both `gemma4:26b-a4b-it-q4_K_M`
(17.99 GB) and `gemma4:26b-a4b-it-mtp-q4_K_M` (18.73 GB), vendor + fixed
90 cases, and manually judged keyword/merge. Regular: scope 16/14/10 v /
16/15/10 f, kw 4.53/4.80, merge 4.80/4.80, bind 11, 202/208 pt/s,
22.9/20.4 at/s. MTP: scope 15/13/9-10, kw 4.60/4.67, merge 4.70/4.80,
196/302 pt/s (faster only fixed), 21.4/27.5 at/s. Regular wins on quality;
MTP is not consistently faster. Ollama 0.40.22 exposes no draft-model /
speculative decoding request option, only the MTP tag. Added rows + reading
to docs/tiny-model-tests.md (25 models / 4,500 runs), noted in README and
.env.example; kept regular downloaded on the server per operator request
(not resident), removed MTP.

---


# Next 8B candidates tested and documented (no swap; rnj-1 unusable)

**Why.** The operator approved testing the next modern ~8-9B candidates
(qwen3.5:9b, rnj-1:8b, Falcon-H1-7B) against the judgement default.

**What shipped.** Pulled and benched all three (vendor/--fixed, 90 cases).
qwen3.5:9b: scope 15/14/11 both, manual kw 4.27/4.53, merge 4.40, bind 10,
slow (240/237 pt/s, 23.0/22.3 at/s, 6.55 GB). Falcon-H1-7B: manual kw
4.40/4.80, merge 4.50, scope 15/14/11, bind 10, slower (278/265 pt/s,
25.1/24.8 at/s, 4.60 GB). Neither beats QAT overall. rnj-1:8b failed all
90 calls in both conditions with llama-server `GGML_ASSERT(hparams.is_swa_any())`
(HTTP 500) on Ollama 0.40.22. Added sorted rows + reading to
docs/tiny-model-tests.md (23 models / 4,140 entries), updated README and
.env.example, and removed the three test models from the server.

---


# AGENTS.md Ollama references updated for split compose layout

**Why.** Following the local-Ollama compose split, AGENTS.md still had the
old single-stack setup commands, Docker Compose invocation and architecture
row.

**What shipped.** Updated Dev Commands to `docker compose up -d` plus the
optional `docker-compose.ollama.yml` fallback and generic model-pull note;
updated the Image Build wording to pin qdrant/neo4j in docker-compose.yml and
ollama in docker-compose.ollama.yml; updated the architecture table's Ollama
row for the external LAN server / optional local fallback.

---


# Local Ollama moved out of docker-compose.yml into docker-compose.ollama.yml

**Why.** Production Ollama runs on the external LAN server, and the operator
asked why the optional local Ollama service still lived in the base compose
file; moving it to a separate compose file keeps the default stack to app
dependencies only and makes the local fallback explicit.

**What shipped.** Created `docker-compose.ollama.yml` containing the pinned
`ollama/ollama:0.40.22` service, its GPU reservation/devices, environment and
`ollama_data` mount, attached to the external `mem-mcp_memory-net` network.
Removed the service and `local-ollama` profile from `docker-compose.yml`;
default services are now `qdrant`, `neo4j`, `mem-mcp`. Updated
`docker-compose.cpu.yml` to overlay `docker-compose.ollama.yml`; updated
`tests.test_env_wiring` to pin the reservation in the new file and assert
base has no Ollama/dependency; updated README quick start, AGENTS.md,
docs/critical-config.md, docs/features.md, .env.example, and ops docs/comments
to use the new file and commands.

**The one thing to rediscover later.** Start base stack first so
`mem-mcp_memory-net` exists, then `docker compose -f docker-compose.ollama.yml
up -d` when local Ollama is wanted; CPU-only local uses `-f
docker-compose.ollama.yml -f docker-compose.cpu.yml up -d` with
`MEM_GPU_EXPECTED=0`.

---


# Larger 8B candidates tested and documented (no swap)

**Why.** The operator requested bench + documentation of granite4.2:8b and
Ministral-3:8b-instruct-2512-q4_K_M as larger judgement alternatives.

**What shipped.** Pulled both, ran vendor/--fixed 90-case benches
(error-free), manually judged keyword/merge answers, added rows (sorted,
with VRAM column) and reading to `docs/tiny-model-tests.md` (P40 table now
20 models / 3,600 runs), and noted the no-swap result in README and
`.env.example`. granite4.2:8b improved scope (15/14/14) but trailed QAT on
manual keywords/merge and speed; Ministral-3-8B had top keyword scores
(4.67) but weak, unstable merge (3.80, invented answer, conflict not
preserved) and slower tokens. Both models were removed from the server
after evaluation; recommended set unchanged.

---


# Gemma-4 Q6_K variants tested and dropped (no swap)

**Why.** The operator asked to add Gemma Q6 tests after the QAT comparison.

**What shipped.** Pulled `hf.co/unsloth/gemma-4-E2B-it-GGUF:Q6_K` and
E4B Q6_K, ran vendor/--fixed 90-case benches (both error-free), and
manually judged their keyword/merge answers on the same rubric. Recorded
the two rows and reading in `docs/tiny-model-tests.md` (P40 table now 18
models / 3,240 runs) and noted the no-swap result in README. E2B Q6_K had
slightly better manual merge/keywords but lower vendor scope/bind, more
VRAM and slower tokens; E4B Q6_K had top scope/keywords but repeated the
fixed-sampling merge weakness and was much slower. Both Q6 test models
were removed from the server, leaving only the recommended set.

---


# .env.example model comments updated with measured findings

**Why.** The operator asked for the benchmark findings to be reflected in
`.env.example` (model sizes, roles, judged scores and per-card guidance).

**What shipped.** Replaced the stale granite-vs-nemotron comparison and
registry-size notes in `.env.example` with the measured all-roles P40
results and manual keyword/merge scores: extraction granite3.3:2b on all
cards, Gemma-4 E2B QAT judgement on 8 GB+, nemotron-3-nano:4b judgement on
4 GB (QAT 4.34 GB does not fit), live inherited on 4-8 GB and nemotron on
16-24 GB; added the 4 GB override snippet and noted larger candidates did
not earn a swap.

---


# README tiny-model recommendation by GPU VRAM; README defaults aligned

**Why.** The operator asked for recommended tiny-model defaults for 4, 8,
16 and 24 GB cards in the README, and the Chat models table still named
the superseded nemotron default for judgement.

**What shipped.** Added `README.md` -> "Tiny-model recommendation (4GB /
8GB / 16GB / 24GB cards)": all cards use `granite3.3:2b` extraction and
`nomic-embed-text` embeddings; judgement is `nemotron-3-nano:4b` on 4 GB
(QAT's 4.3 GB tag does not fit) and Gemma-4 E2B QAT from 8 GB up; live is
granite-extraction default on 4-8 GB and `nemotron-3-nano:4b` on 16-24 GB
where all three fit resident. Updated README quick-start pull commands,
Chat models `.env.example` column and Tech Stack to the current Gemma-4
E2B QAT judgement tag.

**The one thing to rediscover later.** The 4 GB recommendation differs
from `.env.example` on purpose: the recommended QAT judgement model is
4.34 GB on disk and spills on a 4 GB card; nemotron is the fitting
judgement choice there. `.env.example` keeps the 8 GB+ split.

---


# Token throughput kept as objective speed metric in bench output

**Why.** The operator clarified that token-count/throughput speed is
objective and must stay while mechanical quality proxies are removed.

**What shipped.** `model_bench.py` summary markdown now includes explicit
per-model/role `prompt tok/s` and `answer tok/s` columns alongside wall
seconds (raw outputs already carried `prompt_tokens`/`answer_tokens`);
`docs/tiny-model-tests.md` P40 table records the same two speed columns.
Token-count helpers for the retired word-overlap proxies were not restored.

---


# Dropped duplicate Gemma-4 candidate from tests and docs

**Why.** The operator noted one candidate duplicates the official
gemma-4 E2B QAT build and directed dropping it.

**What shipped.** Removed its rows and mentions from
`docs/tiny-model-tests.md` (old all-roles and manual tables, extraction
replay column, judged-keyword table, P40 table, prose), replaced its
Gemma test tag in `tests/test_model_bench.py` with gemma3:4b, and
restated affected counts (old table 13 models / 2,340 calls; P40 16
models / 2,880 calls).

---


# Manual merge/keywords re-score, mechanical proxy removal, dropped family, P40 rerun recorded

**Why.** The operator directed a manual re-evaluation of merge and
keywords across the remaining candidates (merge must keep all facts, invent
nothing, restructuring allowed) and removal of mechanical tests that skew
results toward incumbents, plus dropping one model family from tests, docs
and bench scripts.

**What shipped.** Removed `tokens()`/`retention()` and the keyword
`invented`/`invented_share` proxies from `mem-mcp/scripts/model_bench.py`,
along with their summary/markdown reporting branches, the dropped family's sampling/family/
think-bonus support, and the corresponding tests; kept objective contract
checks (JSON validity, name resolution, production bind gate, filter-echo,
length constraints, deterministic trap regexes, degenerate decode).
Recorded the P40 rerun (17 chat models × vendor/--fixed × 90 cases = 3,060
runs, zero errors/empty) and manual keyword/merge scores (1-5 per answer,
510 keyword + 340 merge answers) in `docs/tiny-model-tests.md`; scrubbed
its rows, bullets, counts and mentions across docs/tests (historical
2026-12-15 counts restated as 14 models / 2,520 calls).

**The one thing to rediscover later.** The old bag-of-words retention
proxy ranked nemotron above Ministral on merge; manual judging rates them
even (4.20/4.10 vs 4.20/4.20). Manual merge is led by gemma-4-E2B QAT
(4.70/4.80) and gemma-4-E4B QAT vendor (4.50); manual keywords by
gemma-4-E2B QAT fixed (4.53), with granite3.3:2b at 4.33 both conditions —
extraction/judgement incumbents unchanged.

---


# Dropped candidate removed from bench chain and tiny-model doc

**Why.** The operator directed that one previously tested candidate
be dropped altogether from tests and docs.

**What shipped.** Removed it from the new-server pull list and the
chained all-roles bench rerun; scrubbed its rows, bullets and
passing mentions from docs/tiny-model-tests.md (counts restated as
17 models / 3,060 calls), the rejected-candidates bullet in
docs/critical-config.md and the schema-fallback caution in
docs/chunking-embeddings-and-llm.md (both genericized, load-bearing
caution retained), and one test docstring. Historical entries in
this file are unchanged. The model remains pulled on the local
Ollama; it was never pulled to the new server.

---


# In-compose Ollama disabled by default behind the local-ollama profile

**Why.** Production Ollama endpoints are supplied by the deployment
`.env`, so a default compose startup should not also start the local
Ollama container.

**What shipped.** Put the retained compose `ollama` service behind
`profiles: [local-ollama]`, removed it from `mem-mcp`'s
`depends_on`, and pinned both properties in
`tests.test_env_wiring.ComposeLocalOllamaProfileTests`. The service
definition and GPU reservation remain available as an explicit local
fallback via `docker compose --profile local-ollama up -d ollama`.
Corrected docs/critical-config.md accordingly.

**The one thing to rediscover later.** A bare `docker compose up -d`
now correctly omits Ollama; absence from `docker compose ps` is the
intended profile state, not a failed startup.

---

# Ollama example/compose defaults restored; LAN endpoint lives in deployment .env only

**Why.** The committed `.env.example` (and compose fallbacks) should
stay generic and machine-agnostic; the 192.168.0.30 LAN endpoint is
deployment-specific configuration, which belongs in the untracked
`.env`.

**What shipped.** Reverted the `22169b1` endpoint defaults in
`.env.example` and `docker-compose.yml` back to
`http://ollama:11434` (compose keeps `${VAR:-...}` interpolation).
The deployment `.env` still pins both knobs to
`http://192.168.0.30:11434`, so the running configuration is
unchanged. Corrected the docs/critical-config.md bullet.

---


# Ollama endpoints repointed to LAN server 192.168.0.30

**Why.** A dedicated Ollama server was added on the LAN; the app's
LLM and embedder endpoints should use it instead of the in-compose
ollama service.

**What shipped.** `MEM_LLM_URL` and `MEM_EMBEDDER_URL` now default
to `http://192.168.0.30:11434` in `.env.example`, in
`docker-compose.yml` (as `${VAR:-...}` interpolation, matching the
other knobs), and in the deployment `.env`. The compose `ollama`
service definition is retained (now unused by the app) as an easy
revert path. Recorded in docs/critical-config.md.

**The one thing to rediscover later.** At reconfig time the new
host answered ping but refused :11434 -- Ollama's default bind is
localhost-only, so the server must listen on 0.0.0.0:11434 and
carry the configured models before any mem-mcp restart, or every
LLM/embed call fails.

---


# Logging coverage review: LLM stats, auth refusals, silent handlers

**Why.** After the source-layout move the operator asked whether
everything is logged. The review found the chat path fully
instrumented, but its routine lines had been demoted to INFO by
81895e9 while production runs at `LOG_LEVEL=WARNING`; `/api` auth
refusals and failed session writes wrote nothing; and several
degraded-path handlers sat at DEBUG or a bare `except`.

**What shipped.** Commit `0c11545`. Every chat call now also writes
one JSON line to `llm_stats.log` through the `mem.llm` logger (pinned
to INFO, own rotating handler, independent of `LOG_LEVEL`) with model,
label, outcome, prompt/system sizes, elapsed time and token counts.
`auth_guard` logs WARNING on an `/api` 401 and INFO on the `/gui`
redirect, and the GUI access line goes through the logger instead of
`print`. `sessions.py` has a logger for failed session persists and
unparseable stored hashes. Scope-backfill snapshot/neighbor/mentions/
stamp failures are WARNING, and corrupt stored metadata JSON warns
before old keys are dropped. New tests: `LlmStatsLogTests`,
`AuthGuardLoggingTests`, a logged session-write failure, a logged
corrupt hash, `ScopeEvidenceLoggingTests`, `FactMetadataLoggingTests`.
Full focused suite: 1963 tests, OK.

**The one thing to rediscover later.** `test_llm_reliability.py` does
not import `common.py`; it AST-lifts `get_llm_response` and the names
in `_HELPERS` into a stub namespace. A new global the stats path
touches (the `llm_stats_logger`, or any helper) must be added there
too, or every lifted test dies with `NameError` rather than a useful
failure. Inside the function, keep the parsed body in its own name
(`counts`): the labelled-call receipt reassigns `timing` to a string.


# Manual judgement of all 3240 bench answers completed

**Why.** The operator asked for every bench answer to be judged
manually by the assistant across all roles, not just keywords
and not by word counts or model-derived references.

**What shipped.** All 3,240 answers (18 models x vendor/--fixed
x 90 cases) judged against case prompts/gold on a 5-point rubric
with C/P/W/E/Z verdicts; scores verified in-file (90 distinct
cases x 36) after recovering several silently lost appends.
Aggregate table and reading appended to
docs/tiny-model-tests.md: the previously tested Gemma duplicate scored best overall
(4.31/4.42), granite3.3:2b best manual keywords (4.73, extraction
incumbent stays), QAT/qwen3.5:4b outscore nemotron on scope+bind
manual judgement too (judgement swap still pending operator
decision). Long answers were judged from dump-capped text
(~240-600 chars) -- recorded as a caveat in the doc.

**The one thing to rediscover later.** score_case.py appends
were repeatedly lost silently; always recompute distinct
case_idx from the file after appending, never trust wc of the
shell echo or summary counts.

---

# Judgement model swapped to Gemma-4 QAT via env knobs

**Why.** The all-roles coded rerun and the manual judgement of
all 3,240 answers both put the challengers ahead of nemotron on
the judgement roles (scope, people_bind, search_rewrite, merge),
with Gemma-4 QAT the most complete of them. The operator
approved the swap ("Update env-example and use sed to update.
Env").

**What shipped.** LLM_QUERY_MODEL, MEM_SCOPE_MODEL and
MEM_MERGE_MODEL set to
hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest in both
.env.example (committed) and the deployment .env (sed, gitignored).
Extraction (granite3.3:2b) and embedder (nomic-embed-text)
unchanged; MEM_LIVE_MODEL deliberately left on nemotron (live
rewrite was outside the recommendation). AGENTS.md stub and
docs/critical-config.md / docs/tiny-model-tests.md role-split
text updated to match. Takes effect on the pending ops mem-mcp
rebuild/restart, which also carries the schema-format, bind-fix,
shadow-removal, diary-scope and restructure commits. Revert: set
the three knobs back to nemotron-3-nano:4b.

**The one thing to rediscover later.** The swap lives in env
values, not code defaults (no code hardcodes the judgement
model); a fresh deployment copying .env.example gets QAT, one
with an old .env silently stays on nemotron.

---

# AGENTS.md updated for the restructured layout

**Why.** After restructure phases 1-2 the paths in AGENTS.md
pointed at the old flat layout.

**What shipped.** Added a Source layout paragraph under
Architecture (src/mem_mcp/{core,domain,api}, tests/, scripts/,
server.py shim rule) and qualified the load-bearing file
references with their new paths. No rule text changed.

---


# Source restructure phase 2: app modules grouped under src/mem_mcp

**Why.** Phase 1 (d6ceaca) separated tests and scripts; the 33
application modules still sat flat in the package root.

**What shipped.** Moved the app modules into
`mem-mcp/src/mem_mcp/{core,domain,api}` (core: common, matching
infrastructure; domain: managers and domain logic; api: gui, MCP,
live notes, backup). `server.py` stays at the package root as a
thin shim inserting the three subdirectories on sys.path before
its bare imports, so the Docker CMD (`uv run server.py`) is
unchanged. `__file__`-relative resource paths repointed to the
package root (templates, skills, session db, .env/LOG_DIR
candidates). Test lifts and script paths repointed to
`src/mem_mcp/<sub>/` literals; `test_docs_trees` globs the package
recursively; the vault-name guard allows the `src` literal in the
migrate bootstrap. Doc command/path examples updated to
`scripts/` and `src/mem_mcp/<sub>/` locations. Full suite 1951 OK.

**The one thing to rediscover later.** Bare module imports work
only because server.py and tests/__init__.py put the three
subdirectories on sys.path -- a new consumer must do the same, or
imports must become package-relative throughout.

---


# Source restructure phase 1: tests/ and scripts/ separated

**Why.** mem-mcp/ held 71 flat .py files (app modules, dev scripts
and 30 test suites in one directory), making the layout hard to
scan and the test command ambiguous.

**What shipped.** Tests moved to mem-mcp/tests/ (with
tests/__init__.py putting tests/, package root and scripts/ on
sys.path for the suites' sibling/script imports) and dev tools to
mem-mcp/scripts/ (model_bench, reindex_chunks,
reindex_diary_keywords, search_batch_test, search_diagnostics,
search_report, migrate_vault_user). Test lift roots repointed one
level up; test_docs_trees now counts modules in package root +
scripts/ and suites in tests/. Run command is now dotted:
`cd mem-mcp && python3 -m unittest -v tests.test_matching_regressions ...`.
Full suite green (1951 tests) under the new layout. Docker CMD and
app imports untouched (phase 2: src/mem_mcp grouping).

**The one thing to rediscover later.** Suites import sibling test
modules and scripts by bare name; that works only because
tests/__init__.py extends sys.path -- keep it when adding suites.

---


# Tiny-model doc recalculated from test logs; keyword quality judged manually

**Why.** The operator asked for the whole tiny-model record to be
recalculated with a new baseline from the test logs, and for keyword
quality to be judged manually by the assistant against the entry
texts -- not against model-generated stamp keywords and not by
word counting.

**What shipped.** Recomputed every table from the raw test
artifacts under unified conventions (34/36 all-roles rows matched
exactly; phi4-mini rows verified manually; Ministral rewrite
filter-echo 3/3 stands under sum-of-echoed-terms; Nanbeige fixed
err 46/46 stands under empty-or-error). Added a Baseline &
conventions section to docs/tiny-model-tests.md and flagged the
legacy bars (granite keywords 99.0%/0 invented, people F1 0.938,
nemotron scope 0 nulls) as historical reference not derivable from
current artifacts. Replaced the subagent judged-keyword section
with main-assistant manual judgement on the same 32 entries:
the dropped Gemma duplicate 4.00 > granite3.3:2b = Gemma-4 QAT 3.67 >
gemma3 3.33 (subagent had QAT first; gemma3 last under both).
Extraction incumbent unchanged.

**The one thing to rediscover later.** Judge keywords against the
entry text, never against stamp keywords: stamps are the
incumbent's own outputs, so overlap rankings are self-favouring
and two honest judgements can still swap the top two.

---


# Tiny-model doc rechecked against artifacts; people-recall definition fixed

**Why.** docs/tiny-model-tests.md had grown through several runs;
the operator asked for a full recheck against source artifacts.

**What shipped.** Every table cell and claim recomputed from the
raw artifacts (36 bench.json files, shadow/extract/judged local
results). The all-roles table matched under its original
conventions (0 cell diffs); corrections applied: people recall is
now the mean over scored cases with non-empty gold (the old mean
counted a correct 0/0 case as 0.0, understating perfect rows as
0.93 instead of 1.00) with a footnote naming the four
partial-n rows; 3 keyword-share rounding cells; granite-4.2 merge
denominator footnoted; extraction-replay proxy counts unified
with the Gemma follow-up (granite invented 3, not-in-text 5/262
and 5/324); stale prose fixed (raw-context range, merge
worst-case qualifier, Nanbeige ~4-5 tok/s bench rate, no
judgement swap was ever decided). Judged-quality section and the
Gemma follow-up table verified cell-for-cell.

**The one thing to rediscover later.** A recall mean that counts
gold-empty cases as 0 silently caps perfect scores below 1.00;
always state the denominator convention next to recall means.

---

# Judged keyword quality: subagent ranking reverses stamp-count order

**Why.** Stamp-overlap counting favours the incumbent (stamps are
its own old outputs) and cannot see duplicates, distorted
spellings, or name-heavy lists. The operator asked for judged
quality instead of word counts.

**What shipped.** A subagent scored all four extraction models'
keyword lists on the same 32 real entries against the entry
texts (relevance/specificity/coverage/redundancy 1-5 + flags):
Gemma-4 QAT 4.00 > the dropped Gemma duplicate 3.91 > granite3.3:2b 3.75 >
gemma3 3.38 — reversing the incumbent's counting lead. Recorded
in docs/tiny-model-tests.md (aggregates only; per-item detail
local-only). No incumbent change: gap is small, QAT faults are
redundancy/spelling, and the re-check belongs on post-schema
stamps.

**The one thing to rediscover later.** Overlap-vs-stamp rankings
are self-favouring whenever the stamp is the incumbent's own
output; judge against the text before swapping extractors.

---

# Gemma-family extraction replay: no Gemma beats granite on keywords

**Why.** Follow-up to the extraction replay: does any pulled Gemma
beat granite3.3:2b at extraction on real diary texts?

**What shipped.** Ran the identical 32-entry production replay for
`gemma3:4b-it-q4_K_M` (QAT and granite
already measured). The duplicate E2B Gemma beat granite on people recall
(97–98 vs 89 of 123 linked) and speed (5.5–6.5s vs 8.8s/item) at a
smaller footprint, but all three Gemmas lose on keyword stamp
overlap (P .24–.34 vs granite .42); gemma3:4b additionally returns
cap-max terms, invents 20, and runs 3–5x slower with GPU spill.
Extraction incumbent unchanged; full table in
`docs/tiny-model-tests.md`. The Gemma-4 E4B QAT pull made during
this follow-up was deleted the same day at operator instruction,
untested.

**The one thing a future reader would otherwise rediscover.** The
coded bench's keyword `invented_share` measures whether returned
terms exist in the text, not whether the *right* terms were chosen;
judge keyword swaps against real-text stamps (or fresher
post-schema stamps), not bench invented-share alone.

---

# Extraction replay on real diary texts: keep granite3.3:2b

**Why.** The coded bench showed Gemma-4 QAT dominating granite3.3:2b
on keywords/people. Before any extraction swap, the same offline
replay pattern as the scope trial (read-only extraction, production
prompts verbatim, local results only) was run on real diary texts.

**What shipped.** Replay executed and recorded in
`docs/tiny-model-tests.md` ("Extraction replay on real diary texts"):
32 keyword-stamped entries stratified by length (43 windows), both
models 86 calls with 0 errors/fallbacks. QAT was ~1.4x faster
(6.45s vs 8.78s/item) at 1.53GB vs 2.34GB resident, recovered more
linked people (recall 0.79 vs 0.72), but keyword stamp-overlap was
worse (micro precision 0.31 vs 0.42; it returns more terms) with
~zero intrinsic inventions for both. Verdict: mixed accuracy — no
extraction swap. Stamp caveats recorded: keyword stamps are the
incumbent's own pre-schema outputs; people stamps are link-filtered
MENTIONS, so precision against them is meaningless.

**The one thing to rediscover later.** Coded-bench dominance did not
transfer to real-text keyword selection (model-vs-model Jaccard
0.29, never identical sets) — replay before swapping extraction,
ideally against post-schema stamps.

---

# In-prod shadow scope removed: no challenger model loaded in production

**Why.** The operator chose removal over fire-and-forget for the in-prod
shadow (46ca497): "I don't want loading model" — production scope
classification must not load a second, challenger model, even log-only
behind a default-off knob.

**What shipped.** `_shadow_scope_classify` and its three call sites in
`migrate_client_context.py` removed; `MEM_SHADOW_SCOPE_MODEL` removed
from `.env.example` and `docker-compose.yml` (an operator-set value in
a deployment `.env` is now simply unused). `ScopeFormatWiringTests`
now pins `format=SCOPE_JSON_SCHEMA` on the shipped scope call and the
shadow's absence from code/env/compose; `ShadowScopeTests` deleted.
Docs updated (`docs/critical-config.md` bullet gone,
`docs/tiny-model-tests.md` shadow section amended). The offline replay
(d683362) is unchanged as the challenger-trial mechanism; its parity /
no-promotion verdict stands.

**The one thing to rediscover later.** Silence where `[shadow_scope]`
log lines used to be no longer means "trial running but quiet" — there
is no trial in production any more; replay offline instead.

---

# Offline shadow-scope replay on stamped classifications: parity, no promotion

**Why.** The in-prod shadow trial (46ca497) is awaited inline, so enabling
it would add challenger latency to live classifications. The operator
asked whether earlier classifications could be replayed offline instead.

**What was found.** Logs alone cannot replay them: `[scope_backfill]`
lines are sparse warnings without item text or complete verdicts, and
`diary_save_entry` stats lines log `content=''`. The stamped scope links
are the authoritative earlier classifications. A read-only Neo4j
extraction inside the mem-mcp container produced a 1,108-item corpus
(local only); 36 items stratified by stamped verdict (16 client+context,
16 client-only, all 4 stamped-generic) were replayed through production
`classify_scope_full` lifted verbatim with only the model swapped
(primary nemotron vs challenger Gemma-4 QAT). Agreement pair 30/36,
client 33/36, related 23/36; against non-manual stamps both score pair
12/18; context reproduction where stamped 12/16 each; on disagreements
the stamp sides primary 2, shadow 1, neither 3. Shadow ~3x faster
(2.0s vs 6.1s per item). No promotion evidence. Full account in
`docs/tiny-model-tests.md` (Shadow trial section); scripts/results stay
local under `/tmp/opencode/shadow_*`, no real names in the repo.

**The one thing to rediscover later.** Fresh primary replay does not
reproduce every stamp (15/18 client on non-manual): fast-path stamps,
enriched classification inputs and client-list drift mean stamp fidelity
is approximate — compare the two models against each other first.

---

# Recommendations 1-3 shipped: prod schemas, bind fix, shadow trial knob

**Why.** The full all-roles rerun (68a6c01) justified no incumbent swap,
but left three actionable findings: schema `format` universally fixes
structure, the people binder's prompt example taught confidence 0.0
against a 0.8 gate, and the closest challenger (Gemma-4 QAT) needed
real-traffic evidence rather than more bench cases.

**What shipped.** (1) `format` schemas in production behind
`get_llm_response`/`get_extraction_response`: `SCOPE_JSON_SCHEMA`,
`KEYWORD_JSON_SCHEMA`, `PEOPLE_JSON_SCHEMA`, `PEOPLE_BIND_JSON_SCHEMA`,
each matching its parser's existing contract, with a WARNING-logged
single retry without the schema on HTTP error (the measured Nanbeige
sampler-init failure is what it absorbs). (2) Bind prompt example
0.0 -> 0.9 with a same-person instruction, live probe 8/11 -> 10/11 on
coded cases; the 0.8 gate stays. (3) `MEM_SHADOW_SCOPE_MODEL`: log-only
`[shadow_scope]` second opinion on the identical scope prompt, wired in
`.env.example` + compose, inert until set. Bench `--fixed` gained the
production bind schema. Full suite 1953 tests OK.

**The one thing to rediscover later.** The shadow trial does nothing
until ops deploys this build *and* sets the knob — an unset knob and a
failed trial look identical in the logs (silence). Promotion of any
challenger needs shadow wins on real traffic; bench deltas of 1 case in
16 are not evidence.

---

# Full all-roles coded-sample rerun completed; no incumbent change

18 chat models x vendor-card sampling and `--fixed` (temperature 0.0 /
top_p 1.0 / repeat 1.0 + JSON-schema `format`) x all seven bench roles on
the renamed coded sample (scope 16, keywords 15, people 15, people_bind
12, search_rewrite 15, merge 10, live 7 = 90 cases per model-condition;
3,240 calls; `think: False`). Full results table:
`docs/tiny-model-tests.md` -> "Full all-roles rerun results".

**The one thing to rediscover later.** Post-guard scope context puts the
incumbents at 13-14/16 vs 15/16 for the best challengers — a 1-2 case gap
that does not justify a swap, and each challenger carries a role defect:
granite-4.2-3b's bind collapses (0-1/12, like granite3.3's 1/12), the dropped Gemma duplicate's
merge worst-case was 0.50, QAT is the most complete challenger (bind 11/12,
merge worst 0.70) but trails on `related`. Also load-bearing: the smallest always-think candidate
returns empty answers under shipped per-case token caps (66-67 of 90 calls)
because its always-think template burns the budget, and Nanbeige's 46
schema-role calls error on sampler init under `--fixed` exactly as the
simplified probe found. `--fixed` vs vendor is a wash overall with named
exceptions both ways (Mistral people 0.47->0.93; granite hallucination
2->9).

---


# Bench harness extended to all roles with corner cases; full rerun relaunched

**Shipped:** the commit containing this entry.
**What:** `model_bench.py` sample extended from scope/keywords/people to
all seven roles with realistic corner cases on the renamed coded sample:
people_bind 12 (no-match and low-information abstention golds, so a
confident wrong bind scores as wrong), search_rewrite 15 (filter-only,
acronym, first-name-only and German queries), merge 10 (incl.
conflicting team counts/dates across source records), live 7 (incl.
smalltalk-only must-not-change and garbled-ASR segments). `score()`
for people_bind now reads candidates from the case, not the legacy
global. Counts: 90 cases per model-condition. `AllRolesCornerCaseTests`
(9) pin counts, corner ids, gold validity and the scoring pins.
Full focused suite green (1938), the two relaunched partial runs
having been stopped by instruction and discarded both times (the
second at 12/18 models, scope/keywords/people only; preliminary
chat-recorded analysis found no switch justified post-guard).
**Lesson:** a partial rerun on a sample you are about to change is
spent GPU with no record value — discard it loudly in the doc rather
than letting stale partials harden into findings.

---

# Task history compacted; stray learnings moved to docs/

**Shipped:** the commit containing this entry, on top of `557a634`.
**What:** This file rewritten from 2,778 lines / 66 entries to the compact
record below: same-feature entries merged, process noise and the completed
sharing execution plan dropped, every commit hash from the old record (plus
several never recorded) preserved in the entry that shipped it. The two
learnings found only here — the `AND`-without-`WHERE` trap in
`db_list_action_items` and `origin_allowed` semantics — were added to
`docs/features.md` and `docs/live-notes.md`; the `test_docs_trees`
derived-set guard is now described in `docs/focused-tests.md`.
**Lesson:** a history entry is a pointer, not a second copy of the rule —
the rule belongs in `docs/`, the entry keeps the hash and one line saying
where to look.

# Tiny-model bench: coded people, fixed pipeline, model rejections

**Shipped:** `557a634`, `feb583b`, `bc03578`, `71b20b6`, `1ff986f`,
`f6a7eb8`, `1b85284`, `575d3cd`, `b24937c`, `b200070`, `b73ec82`, `c63fa65`,
`f8534dd` (harness), `4dcc938`, `329973a`, `d98d5b5`, `5e83db9`, `f78f395`,
`64fb44e` (evaluations).
**What:** `model_bench.py` built out (per-model vendor sampling/reasoning
allowance, persisted calls, `--fixed` pipeline), then run repeatedly over
fictional and coded people texts. Coded labels became unique invented names,
gold answers carry full names (first-name-only mentions are deliberately
coded as trap noise), and a bigger coded sample (15+ cases) was added.
Nanbeige and Tiny Aya were evaluated and rejected; repeated reruns
(fixed-pipeline parity over 18 models, complete fictional rerun over 13)
updated the record.
**Lesson:** measurements live in `docs/tiny-model-tests.md`, not here —
schema `format` fixes structure, not semantics; greedy decoding does not
stop priming; a sampler hard-fail on one Ollama version needs a no-format
fallback before the model is rejected. Do not re-litigate model choice from
this entry.

# AGENTS.md lean passes

**Shipped:** `4023a6d` (pass 1), `e7fbd25` (pass 2).
**What:** Long `AGENTS.md` sections moved verbatim into `docs/*.md`, leaving
stubs with the hard rules and a pointer; Document Map added. Second pass
moved the remaining topics (auth, sharing, config, scope, backup,
chunking/embedding/LLM, status widget, gotchas, search).
**Lesson:** stub headings are load-bearing — `docs/*.md` cross-references
name them, so rename or move a stub only with its referrers. New topic
detail goes in `docs/`, the stub keeps only the rule.

# Ollama pinned to 0.40.22

**Shipped:** `63ee5bf`.
**What:** All three backing services pinned to exact tags
(`ollama/ollama:0.40.22`, `qdrant/qdrant:v1.19.1`, `neo4j:5.26.0`) after
`:latest` silently upgraded Ollama twice.
**Lesson:** an unpinned bump is a silent API change — Ollama moved its embed
route (hence the dual `/api/embeddings` + `/api/embed` client) and
`backup.py` depends on Qdrant's snapshot API. Bump deliberately and re-run
the backup round trip. See `docs/critical-config.md` and AGENTS.md
(Image Build).

# Smaller fixes recorded only in git log

**Shipped:** `5d8d458`, `d9d140f`, `aa4463e`, `81895e9`, `d9afde4`,
`46ef876`, `a246022`, `ed5c4ff`, `1f03423`.
**What:** Retired 12 zero-use MCP tools and de-duplicated MCP descriptions;
instrumented search/diary paths; diary sync made concurrent-safe; log
silence/cap rewrite; live-notes origin matrix and zero-segment/409 TODOs
documented; diary entries classified for scope on create, and
already-scoped entries are no longer reclassified on re-save. (Two live
fixes from the same window, `49e591a` gate leak on setup failure and
`2726de7` null-free count, are recorded with the live entries below.)
**Lesson:** if it shipped, it goes in the entry that shipped it — these
were findable only by `git log` archaeology.

# Hand-maintained lists drift; guards derive their sets

**Shipped:** `ba1e938`, `4a72a68`, `66a3929`, `d056616`, `729b71e`,
`98dbfd7`, `da0d4ca`; the `Optional` import defect shipped in `9b2f650`,
fixed in `811f28d`.
**What:** README/CLAUDE module trees, the suite command, and the MCP tools
table each drifted from reality independently (a module in neither tree, 28
suites claimed vs 30 on disk, 22 of 29 tools documented, the model harness
described nowhere). `test_docs_trees.py::DocTreeDriftTests` now derives
modules and suites from the directory; the MCP table is checked by
AST-walking tool definitions.
**Lesson:** a guard that enumerates its subjects by hand protects only the
files someone remembered — derive the set (see `docs/focused-tests.md`, and
the same principle for `.env.example` in `docs/gotchas.md`). `Optional`
unimported in `matching_utils.py` passed every local suite and failed only
in the 3.11 container — see the Python 3.11/3.14 hazard in
`docs/gotchas.md`.

# Per-client ASR mishear corrections

**Shipped:** `ea6d306`, `6e6e905`, `a85bdf2`, `fea64ba`, `c120639`,
`787eb0b`, `5a8fd2b`, `7d9a582`.
**What:** `:TermCorrection` nodes per client (`wrong phrase -> right
phrase`); engine in `asr_corrections.py` (case-insensitive, word
boundaries, longest trigger first, never chains); applied inbound in diary
and scoped-fact saves; retroactive sweep is preview-then-apply; CRUD,
preview and apply routes under `/api/live/corrections`.
**Lesson:** `db_client_correction_rules` never raises (unknown client = no
rules) while the CRUD routes refuse an unknown client — two different
contracts on purpose; ineffective correction (already correct) must stay
distinguishable from failure. Full account: `docs/asr-corrections.md`.

# Markdown editor actions and diary action checkboxes

**Shipped:** `ba95e75`, `cdd114b`, `e31d377`.
**What:** Diary entry editor gained a Markdown textarea (single source of
truth, `setRangeText` for undo-friendly replacement), action items name
their source entry, and diary actions render as interactive checkboxes
placed at the bottom of the entry.
**Lesson:** the narrowing filters in `db_list_action_items` must assemble
into one `WHERE` — an unconditional `AND` clause was a syntax error
swallowed into an empty list. See `docs/features.md` (Open Commitments).

# Diary extraction: both passes, shared prompt preamble

**Shipped:** `c288831`.
**What:** Keyword and people extraction run over whole-item windows sharing
one prompt preamble with the task at the end, so the prompt cache actually
hits (`prompt_eval_count` pinned in tests).
**Lesson:** a helper lifted into a test must carry both
`_KEYWORD_EXTRACT_TASK` and `_PEOPLE_EXTRACT_TASK`, or the `NameError` is
swallowed by the per-window `try/except` and zero prompts reach the model
while parsing `[]`/`None` looks legitimate. See `docs/features.md` and
`docs/chunking-embeddings-and-llm.md`.

# Dashboard UX pass and My Actions tab

**Shipped:** `79d68ef`, `9006213`, `8c51ac9`.
**What:** Scope panel switcher, client panel navigation, diary screen
layout fixes, and a My Actions tab whose scope follows the same filter
modes as the rest of the dashboard.
**Lesson:** assert the emitted markup, not prose — an `assertIn` over
template text passed on a comment while the rendered panel was wrong. See
`docs/focused-tests.md` (`ScopePanelSwitcherTests`) and the mobile-layout
traps in `docs/gotchas.md`.

# Open commitments register (ActionItem)

**Shipped:** `2e53240`.
**What:** `ActionItem` nodes reconciled from diary text
(`authoritative=False` until a human claims them), keyed by normalised
text, not id.
**Lesson:** reconciliation keys on `normalise_action_text`, and
`authoritative=False` is what keeps machine-extracted items from
overwriting human-edited ones. See `docs/features.md` (Open Commitments).

# Meeting-prep brief

**Shipped:** `6276d36`.
**What:** `GET /api/clients/{id}/brief` and the dashboard brief render the
client's material first, then optionally enrich it with the model.
**Lesson:** render first, ask second — if the LLM call fails the rendered
brief still goes out (`degraded: True`), so an outage costs enrichment, not
information. See `docs/features.md` (Meeting-Prep Brief).

# Stakeholder roster

**Shipped:** `9055948`.
**What:** Roster of people per client/project from both scope halves —
direct `MENTIONS` scope and people reached via scoped diary entries — with
staleness (`MEM_ROSTER_STALE_DAYS`) surfaced rather than hidden.
**Lesson:** reading only one scope half silently shortens the roster; a
docstring/test sort-order mismatch hid the triple-sort key too. See
`docs/features.md` (Stakeholder Roster).

# Decision log

**Shipped:** `5d33c60`.
**What:** Decisions extracted per client with `decidedAt` taken from the
source entry's date, never wall-clock; reconciliation is reversible in
exactly the states the source allows.
**Lesson:** withdrawn decisions can be revived; superseded and reversed are
terminal — both the reconciler and the withdrawal pass must protect
terminal states. See `docs/features.md` (Decision Log).

# Engagement timeline

**Shipped:** `5287c7e`.
**What:** Per-client timeline grouping meetings, decisions (nested under
their meeting), and commitments, with undated items shown as `Undated`
rather than dropped.
**Lesson:** cap before grouping, or one noisy meeting eats the window; the
shared panel must say when it skipped decisions/commitments rather than
render a shorter story silently. See `docs/features.md`
(Engagement Timeline).

# Deliverables register, reconcile reversed

**Shipped:** `4e9d661`.
**What:** Delivered artifacts reconciled per client; a first version
deleted superseded entries — reversed.
**Lesson:** the same word means three things here: commitments withdraw,
decisions stay when withdrawn, deliverables are **never** deleted (no
`authoritative` flag; `test_a_delivered_artifact_is_never_deleted`). See
`docs/features.md` (Deliverables).

# Search: dates and people narrow, scope only prioritises

**Shipped:** `9b2f650`.
**What:** `after`/`before` and `person` filters remove records (the fetch
window widens ×8 to compensate); `client`/`context` remain ranking signals
that never exclude.
**Lesson:** narrowing filters and scope-priority ranking are opposite
vocabularies — fact dates are read from Neo4j, diary dates from the
payload, and `person` resolves through `people_match_allowed`. See
`docs/search.md`.

# Skills: discovery, search-and-recall, three read skills

**Shipped:** `91843d4`, `1a4914e`, `37ec07e`.
**What:** Skill catalogue with front-matter descriptions the model can
address by name (`_skill_reader`), a read-side search-and-recall skill, and
three read skills (briefing, roster, commitments).
**Lesson:** a skill that names a nonexistent tool is worse than none — say
the dashboard action instead of inventing a tool; the reader must be a
factory (`_skill_reader`), not a loop closure over the catalogue. See
`docs/features.md` (Skills System).

# Live notes: 2026-11-03/04 fixes, diary entryId

**Shipped:** `8937a8e`, `793f867`, `7b6cbb7`, `7773adc`, `27d39d2`,
`c3462d1`, `c5d4793`, `8d68f60`, `9ad8617`, `1f9c375`, `49e591a`, `2726de7`.
**What:** Real tool calling with pause boundaries and VRAM-aware ASR;
multi-paragraph notes; diary `entryId` updates fill name/timestamp from
the stored row (the id is derived from the timestamp, so re-deriving treats
an edit as move+delete); note structure checked by the prompt, not a
guard; an empty note is never offered as an answer
(`note_structure_problem`, remembered gate release surviving reload); Stop
works when capture never became active; a browser extension's messaging
error is downgraded and labelled as the extension's, not ours; stale
`Recording` sessions repaired against gate truth at boot (`ok: False`, not
a failed startup) and after diary `await` on the sync
`db_get_diary_entry`.
**Lesson:** `await`ing the sync `db_get_diary_entry` crashed production
and awaitable-tolerant stubs hid it — pin the real sync shape. See
`docs/features.md` (Diary) and `docs/live-notes.md`.

# GPU reservation in base compose; degenerate-decode and CPU-label fixes

**Shipped:** `d654e26`, `94251f3`, `650b6bc`, `0cfb57b`, `09b34eb`.
**What:** GPU reservation moved into the base `docker-compose.yml`
(CPU-only hosts use the `!reset` overlay + `MEM_GPU_EXPECTED=0`); Granite's
looping degenerate decodes handled by the one-retry-stronger-sampling path;
the `100% CPU` status label fixed — it was a wrongly-dropped overlay, and a
`cuInit` wedge is distinguishable from it by the Vulkan-on discriminator in
the logs.
**Lesson:** remedy order is `ollama stop` → docker restart → reboot, and
the watchdog lives host-side (`ops/gpu-watchdog.sh`), not in the container.
See `docs/critical-config.md` and `docs/chunking-embeddings-and-llm.md`.

# Live notes: 2026-10-27 incident fixes

**Shipped:** `e331da3`, `074f8af`, `b5be2e1`, `4d04abd`, `750622f`,
`e63df31`, `d917a72`, `22af55d`, `b3fc2fe`, `258e058`, `c810085`, `dd1b8b5`,
`3457e85`, `5e45270`, `2d3e6e0`.
**What:** Recording start (nginx `Upgrade` forwarding, 426-not-401,
`_request_path` root-path stripping, cheap ASR languages probe); session
middleware inside the gate (registered last = outermost, asserted at boot);
silent recorder fixed (browser `AudioContext` before any `await`); pause
no longer hangs up the last utterance (silence → `MSG_FLUSH` → await
`stats` ack → close); the ASR-token form made a real `<form>`
(`type="button"` trap); pause-while-summarising gets a third
`liveGatePending` flag and 409-as-wait; references replace (omit keeps,
`[]` clears) with a deterministic title fallback; degenerate/repeat-abort
decodes retry once at stronger sampling; CPU-inference empties blamed only
via `_ollama_timing`; panel events via SSE `_announce` from below the HTTP
layer; Vulkan `device lost` from VRAM over-commit; garble licence bounded
to correcting misheard words; summarising captions via
`segment_paragraphs`.
**Lesson:** the pause sequence and its ordering (silence -> flush -> stats
-> close, gate release before the paused ack) are the contract — see
`docs/live-notes.md`; `options=` from the caller must win over defaults
including `temperature`; `LiveNoteTooLong` must be re-raised before the
parse-error handler. VRAM pins: `docs/critical-config.md`.

# Live notes: the epic (capture, ASR proxy, storage, REST, Setup, tab)

**Shipped:** `30f3715` (plan), `06bd3f0`, `f644781`, `8d43536`, `8546b63`,
`5e36c71`, `ea5fe2d`, `c053471`, `590ad58`, `ef7d90a`, `9ee8b08`, `fca4fbf`,
`05be22b`, `40c2330`, `e40177c`.
**What:** L1–L11: config and ASR token store with pure helpers;
transcription storage with one-way `REFERENCES` links written directly
(never `db_link_facts`); ASR WebSocket proxy; capture client, note jobs
and REST; Setup ASR-token card; Live tab and mobile layout; docs and
verification close-out.
**Lesson:** pause is not disconnect — drain before cancel; rank candidates
before capping; consumed markers are the durable truth, not in-memory
state; the note prompt is four asserted blocks. Audio always wins over
LLM/embedding work (`LivePriorityGate`). Full account:
`docs/live-notes.md`.

# Project/Context sharing shipped (execution plan executed)

**Shipped:** `17cf318`, `5ecc812`, `f1dea37`, `2577a3d`, `89c508d`,
`15b7ccd`, `02a29e1`, `f6750f5`, `90629f5`, `78d3efa`, `3d8a969`, `59549d9`,
`423ce1f`, `48e8728`, `a66173a`, `239e13b`, `f25a3c0`, `c1bd31d`, `51fb577`,
`0395c12`, `7b1837f`, `f19dcd2`.
**What:** One client/context shared to one other user, read-only or
read-write, behind `MEM_SHARING_ENABLED=0` (off by default; flag off →
every share route 404s and read paths are byte-identical). The original
execution plan (dropped from this file; recoverable from git history)
proposed a Neo4j+SQLite mirror; as shipped, SQLite (`audit.db`) is the
only source of truth with no Neo4j mirror.
**Lesson:** visibility is the single rule `_shared_record_visible` (any of
`FOR_CLIENT`, `IN_CONTEXT`, or a granted `RELEVANT_TO` target); read paths
widen then filter per row, and a grant never widens to the owner's other
records or re-shares transitively. Full account: `docs/sharing.md`.

# Backup skip: timestamps, not content digest (reversal)

**Shipped:** `be36b29` (content-digest version, superseded), `dbb0c58`
(timestamp fingerprint).
**What:** The scheduled backup skips when nothing changed since the last
complete savepoint; the first version hashed node/relationship content per
run — measured excessive (one full graph scan per scheduled run) and
replaced.
**Lesson:** the fingerprint is newest `updatedAt` per label (stamped at
both ends of every write and link) plus counts plus relationship total; an
unreadable fingerprint never matches, so a store that cannot be read takes
the savepoint instead of silently skipping. Any write path that does not
stamp `updatedAt` is invisible to the check. See
`docs/backup-and-restore.md`.
