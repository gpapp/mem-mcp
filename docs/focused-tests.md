# Focused tests

Moved verbatim from AGENTS.md (Code Quality -> Focused Tests). The run command and the hard rules stay in AGENTS.md; per-suite detail lives here.

### Focused Tests

The dependency-light regression suite covers matching, scope compatibility, scope-name and `Client:`-header resolution, duplicate scoring and clustering, merge validation, merge callback ordering, People candidate resolution, LLM prompt contracts, and the chunking split. Two more suites need no database either: `test_embedding_reliability.py` lifts the real functions out of `common.py` with `ast.get_source_segment`, and `test_cypher_safety.py` lints the Cypher in every module (see Gotchas for why). `test_backup_compression.py` uses the same `ast` lift for the snapshot compression helpers, since `backup.py` also cannot be imported without `httpx`. `test_people_extraction.py` lifts `people_extract_windows` and the whole of `extract_diary_keywords` out of `diary_manager.py` for the same reason, and *calls* the keyword extractor against a stub LLM rather than only reading its source. It also holds `ReclassifyIsScopeOnlyTests`, which lifts `_classify_and_link_diary` out of `migrate_client_context.py` and runs it with every people extractor bound to a stub that raises, so the test passes only if the function genuinely cannot reach them — a substring guard on that module could not see a twin defined in a sibling, and did not when it mattered. `test_graph_scope.py` lifts the graph scoping and cap policy out of `fact_manager.py` the same way. `test_matching_regressions.py` also holds the `RELEVANT_TO` selection tests — `RelatedClientSelectionTests` **calls** `_related_clients_for` lifted out of `migrate_client_context.py`, and `ScopePromptTests` pins the prompt *sentences* above, because a prompt is text and no other test in the suite notices when a sentence changes. `test_llm_reliability.py` lifts the chat path out of `common.py` the same way and, unlike the others, *raises* from its fake client: the defect it guards was the absence of a log line, which no source assertion can see. Its `ConflictLoggingTests` extends that to the 409 path, and is the reason `_def_segment()` exists — slicing a function to the next `"\ndef "` runs to EOF when the PEP8 two-blank-line gap intervenes, which an `assertIn` cannot detect and an `assertNotIn` only detects by finding something in the rest of the file. `test_mobile_layout.py` reads `templates/dashboard.html` and asserts the properties of the responsive stylesheet — no browser is available here, so it cannot check that the page looks right, only that the things a regression would silently undo are still in place. It also holds `ScopePanelSwitcherTests` (the client panel's six-question switcher, asserted against the emitted markup rather than the prose around it, because a comment quoting the old shape must neither satisfy nor defeat the guard), `LiveLevelMeterTests` (the live level meter, including that its input is the block that was actually sent and that a paused recorder cannot leave the bars standing), `CollapsiblePanelsTests` (the merged memories filter sidebar and single diary sidebar with collapse selectors that leave `#memories-list`/`#diary-dates-list` visible), `DiarySidebarTests` (one diary sidebar holding calendar + entries, no `.diary-list-col`, the 340px width and mobile bound/order), and `ScopePanelFillTests` (the client scope panel's flex fill, the stacked 50/50 `has-brief` split, CSS-class status/body sizing and the `has-brief` class wiring). `test_env_wiring.py` reads `.env.example` and `docker-compose.yml` and asserts every documented variable actually reaches the container (see Gotchas for the incident). It also holds `ComposeGpuDeploymentTests`, which parses every `docker-compose*.yml` with a loader that preserves the `!reset` tag: one file may declare the GPU reservation, the base file must declare it, and the CPU overlay must *reset* `deploy`/`devices` rather than omit them (compose appends and overrides, it never removes, so an overlay that only stayed quiet would leave a CPU host with the request it cannot satisfy). The tag is the assertion, not the key — a key that is present without it passes a naive check and does nothing.

**A test of a helper is not a test of its call site.** `OllamaModelMatchTests` covers `_ollama_model_matches` directly, and re-injecting the old `if model in installed` into `ensure_ollama_models` left all of them green — the download bug lived in the caller. There is now a tenth test that asserts the call site, for the same reason `WriteOrderingGuardTests` exists. Whenever a bug is a wrong call rather than a wrong function, pin the call.

`test_status_monitor.py` is the eleventh suite and the only one that imports its subject directly: `status_monitor.py` is standard-library-only (no `httpx`, nothing from `common`), so its snapshot builder, change fingerprint and subscriber plumbing are **called** rather than lifted out of the source. That matters because every defect worth guarding there is a "this looks right and is wrong" — a cold model labelled `100% CPU`, a fingerprint that fires on every poll, a publish that blocks on a browser that stopped reading — and none is visible in the shape of the code. The same file also lifts `fetch_ollama_status` / `unload_ollama_model` out of `common.py` and `api_unload_model` / `_status_snapshot` out of `gui.py` with `ast.get_source_segment`, because those three cannot be imported here. It calls `build_status` for the CPU-fallback warning in all four shapes (resident with no VRAM, split, cold, unknown size) and then drives `MEM_GPU_EXPECTED` through the lifted `fetch_ollama_status`, because a helper that is tested and never handed its flag is the defect a helper test cannot see. `ImportDisciplineTests` imports the module in a **subprocess with httpx blocked at the import hook** rather than searching the source for the string: a docstring mentioning httpx is not an import of it, and that is the `assertIn`-over-a-whole-file lesson again. `test_mobile_layout.py::StatusWidgetLayoutTests` pins where the widget is allowed to sit — see "Server Status Widget" for why that is not a free choice.

`test_sessions.py` is the twelfth suite and it *imports and calls* `sessions.py`, which is stdlib-only by design for exactly this reason. It covers the session lifecycle (absolute-not-sliding expiry, the exact deadline boundary, expired rows deleted on read, logout-everywhere), the credential guard (`session["pass"]` raising at three layers), the middleware itself driven with real ASGI messages — including that the response body passes through untouched, which is the SSE property — and the PSK store (no plaintext on disk, a 10-char prefix that cannot authenticate, a session id refused as a PSK before the DB, ownership-scoped revocation). It also holds `Python311AnnotationTests`; see Gotchas for why that one is structural.

`test_auth_guard.py` is the thirteenth, and it covers *which credential wins* rather than whether one is valid, so it is separate on purpose: `HeaderPrecedenceTests` pins the order, `McpAuthGuardTests` drives the real guard class with each credential carrying a **distinguishable owner** so a status-only assertion cannot hide having picked the wrong one, and `WiringTests` pins the things that would silently re-open the hole — no `auth_basic` in the nginx MCP location, `session.clear()` before login writes `user`, no template rendering `AUTH_PASS`, the bridge reading `MEM_VAULT_PSK`. `ApiAuthTests` and `CorsAndDocsTests` cover the *other* half of the chain (the `/gui` + `/api/*` gate and the two unmatched surfaces), and every one of the six defects they guard was verified to bite by re-injection.

`test_google_auth.py` is the fourteenth, and after the OAuth rewrite it is a
stdlib suite that **imports its subject directly** — `google_auth.py` depends on
nothing but `urllib`, which is the practical payoff of dropping the pasted-token
flow. It has one test seam, the `opener` argument threaded through
`_request_json`, and everything else is the real function: `ExchangeCodeTests`
asserts the *form* posted to Google's token endpoint (the secret in the body, never
in the URL), `FetchUserinfoTests` covers the profile mapping including that `sub`
is never derived from the address and that only `is True` counts as verified, and
`SecrecyTests` plus `FailureReportingTests` pin that no code, token or secret
appears in any exception message — the message reaches a response body, and one
exception type for every failure is deliberate, because a caller distinguishing
six classes will render the wrong one. `assertLogs` there is not decoration: a
network failure that raises without logging is the absence-of-a-log-line bug this
repo has already been bitten by once.

`test_vault_migration.py` is the sixteenth suite, and it **imports
`scoped_ids.py` directly** — that module is standard-library-only (`uuid`) for the
same reason `sessions.py` and `matching_utils.py` are: the id derivation is the
one part of a vault move that has to agree with `db_create_client`, and a helper
that cannot be imported on a plain box cannot be compared against it here.
`migrate_vault_user.py` cannot be imported (no `qdrant_client`, no `common`), so
its Qdrant and graph functions are lifted with `ast.get_source_segment` and
**called** against fakes — the properties worth guarding are behavioural, since
the whole module is about an order of operations that is invisible in the shape
of the code. `PerformMoveOrderTests` is the call-site guard for the defect that
shaped the planner: `IdRemap.contexts` and `IdRemap.context_parents` have the
same shape and the same key type, so passing one where the other belongs is
silent, and `MoveGraphTests` cannot see it because it calls `move_graph` directly
with its own dict. `PaginationTests` models Qdrant's `offset` as a cursor over
the collection's own order rather than an index into the filtered result, because
`move_qdrant_user` mutates the filter it is paginating over and the other model
would make it drop points. `VerifyTests` and `RunTests` likewise **call** the
verification pass and the entry point against fakes — a `_StubCommon` is
installed in `sys.modules` because `run()` does `from common import …` inside its
own body and a namespace entry cannot reach that.

`test_registration.py` is the fifteenth suite, and it is deliberately its own file rather than more classes in `test_sessions.py`: registration is a **third** credential surface, and the only one that is *unauthenticated by design* — the signup routes live under the `/api/auth` allow-list, which is what makes an account creatable at all — so burying it in a suite about the two properly-protected gates would hide the one fact that matters about it. It **calls** `sessions.py` directly for the credential store, the scrypt hashing and the throttle, and lifts `_verify_account`, `_require_registration`, `registration_config` and both signup routes out of `gui.py` with `ast.get_source_segment` (gui.py is not importable on a machine with no fastapi). The lifted routes are async, and the harness drives them through `asyncio.run` for a reason that is worth stating because it is not visible in the code: an un-awaited coroutine enters no function at all, so every guard in the class would have reported green against routes that were never called. That was a real harness bug while the suite was being written, and it is invisible from the outside — the tests pass either way, they just test nothing. `CallSiteTests` pins what no source test above can otherwise see: both login paths going through `_verify_account` rather than each picking a store for itself (an address can be in `credentials` *and* htpasswd, and the two stores have different rotation rules); the throttle textually *before* the flag check, so turning registration **off** removes the rate limit from a route that is still mounted and the counter only ever sees successful attempts; and `McpAuthGuard` containing no `register` at all, which is the `/mcp` half of the rule stated above. `LandingPageTests` pins the template's `minlength` against `sessions.MIN_PASSWORD_CHARS` — a cross-file contract between two modules nothing else would notice drifting, and one that fails silently as a signup form that rejects passwords the backend would have accepted. After the rewrite to username + verified email it also pins each half of the form to **its own** flag, and asserts the page contains no pasted-token field at all; `VerificationMailTests` covers the confirmation mail, and `GoogleSignInTests` / `GoogleSignupTests` drive the redirect endpoints end to end with a fake opener. One harness lesson from that rewrite is worth keeping: **the routes `return` a `RedirectResponse`, they do not raise**, so `assertRaises(_Redirect)` against a route that forgets to return one passes on a route that was never correct — the helper asserts the return value is a redirect, which fails loudly instead.

`test_live_notes.py` is the per-feature live-notes suite: it imports the
stdlib-only `live_notes.py` directly for prompt/budget/validation helpers and
lifts functions from `live_storage.py`, `live_corrections.py`, `live_jobs.py`
and `live_pipeline.py` with `ast.get_source_segment` for storage, corrections,
jobs, the pipeline runner and the scheduler. Its background classes are
`LiveContinuationTests`
(canonical assistant turn, `live_history_chars`, budget including history,
prompt authority), `LiveContinuationCacheTests` (fingerprint and
invalidation), `ContinuousSchedulerTests` (default no-op, debounce coalescing,
active-job guard, dirty resume), `LiveNoteUpdateEventTests` (SSE snapshot
payload and ordering), `ContinuousConfigTests` (debounce knob documented and
forwarded), and `LivePanelPushTests` (note-update replacement,
other-transcription ignore, no status polling). Since transcript reconstruction
landed, the continuous scheduler starts transcript jobs (never note jobs) and
note commits now come from pause-triggered or paused manual note jobs.

`test_live_transcript.py` is the transcript-reconstruction suite. It imports
`live_transcript.py` directly — stdlib plus the pure helpers from `live_notes.py`,
so it stays dependency-light — and lifts the shipping live modules
(`live_storage.py`, `live_corrections.py`, `live_jobs.py`, `live_pipeline.py`),
`gui.py` and `dashboard.html` surfaces with `ast.get_source_segment` and the
shared Node fake-DOM harness where a helper test cannot see a call site. Its classes are
`RenderTextTests` (deterministic speaker paragraphs and natural timestamps, empty
blocks skipped), `ContextTailTests` (bounded context tail keeps the newest speech
in order), `ReconstructPromptTests` (faithful/no-summary, boundary repair,
spoken self-correction/editing rules, original language, JSON schema),
`ParseReconstructionTests` (strict JSON, source-id coverage, unknown/missing/
duplicate ids, boundary/consumed-state crossings, time anchoring, invalid input
rejected), `BlocksToNoteSegmentsTests` (block-to-note adapter keeps source ids
and boundaries), `TranscriptStorageTests` and `TranscriptInvalidationTests` (node
fields, revision-guarded commits, dirty `reconstructedRevision=0` marker,
first-reconstruction `notedRevision` migration, raw edit/delete and correction
invalidation/rederivation, refresh publication and failures leaving dirty state),
`TranscriptJobTests` (job snapshot/statuses, cancellation/deferral, serialization
against note jobs, continuous scheduler dedupe, retry/error logging),
`LiveApiRouteTests` (detail/list shapes, 409 guards while reconstruction runs,
paused/recording raw-edit behavior, manual note action chaining, correction-sweep
409, user-scoped SSE payloads), `MemoryReexportTests`, `PausePipelineTests`
(pause/stop server-side scheduling, reconstruct-then-note chaining, failed/
deferred reconstruction skips the note stage, coalescing), `NoteFromTranscriptTests`
(note input uses reconstructed blocks, `notedRevision`/consumption markers commit
only after success, rebuild all, references/tool/continuation behavior), and
`LiveTranscriptPanelTests` (primary reconstructed pane, collapsible raw segments,
SSE stale-id/revision guards, open raw editor protection, paused-ack no
auto-summarize, recording-time note controls disabled, mobile scroller release).

`test_llm_harness.py` is the harness's own suite and imports
`llm_harness.py` directly, with a stub `common` in `sys.modules` for the import
(`llm_harness` imports `common`, which pulls in the database drivers) and the
transport patched per test. It pins the core contract - seed order (system,
history, prompt), the settings that reach the transport (options, sampling,
`num_predict`, timeout only when set, response format, tools), the generated
conversation id forwarded and kept across `reset()`, a `history_seed` copied
rather than mutated, the parse hook, and an empty answer staying a string - and
the tool loop: a call honoured and appended, every call in one turn appended in
order, an async tool awaited, invalid JSON arguments and a raising tool
reported to the model while `raise_tool_errors` types re-raise, an empty
refresh not appended, the round cap returning the last content, the prefix
never rewritten between rounds, and each tool round logged with the
conversation id.

`test_chat.py` is the chat-tab suite. It is dependency-light - fake tool
callables and a fake LLM call, no database driver - because `chat_manager`
resolves `mcp_tools` and the managers inside the functions that need them, never
at import time. Its classes are `PresetTests` (the tiny/small/large mapping and
that only configured presets are listed), `RegistryTests` (the registry names
pinned against the read-only allow-list and the absence of scope/limit keys from
every model-visible schema), `AdapterTests` (the argument filter, each scope rule
- prioritise, filter, root check, client-needed note - and the result cap),
`PromptAndLimitsTests` (the system prompt with and without a primed clock line,
`format_context_time` for garbage/oversized/offset values, history sanitisation
with folded tool rounds under the per-step and total budgets, the marker kept
outside them, the compact transcript carrying no timestamp but keeping tool
lines and the previous summary, chunk folding with a fake LLM, and the compact
prompt's target length), `JobTests` (the chat job's event order, the usage event
and its absence when counts are missing, blocked/preset/cancel paths, and the
compact job's progress/summary events), `FrontendTests` (dashboard registration,
the partial's controls and assets, `node --check` on `chat.js` plus the
no-client-slice and null-count guards, the compact controls, and the explicit
step toggle), `ScopeMatchTests`, `JobStoreTests` (ownership, TTL sweep) and
`RouteTests` (models payload `contextTokens` / `overheadTokens`, message and
compact request validation, job creation and foreign-job rejection, the event
stream draining and closing, and the asset routes).

`test_dashboard_split`, `test_dashboard_theme`, `test_dashboard_ia` and `test_dashboard_history` are the dashboard front-end suites: no browser runs here, so they pin the wiring a restyle can silently break. `test_dashboard_split` holds the structure - load order (`core.js` first; the page's script list equals `js/` on disk), the 3-line header contract, `DASHBOARD_ASSETS` equal to the page's scripts plus `dashboard.css` - and the wiring guards: every inline handler in the templates names a function declared in `js/*.js`, and every id the JS queries is in the expanded markup, created by a script, or provided by a documented runtime injector (`chat_tab.html`), with parameter-only queries pinned by name so a new one cannot slip in. `test_dashboard_theme` pins the token blocks (both themes define the same set; no raw color outside them) and the theme runtime: the pre-paint head script before the stylesheet, `applyTheme`/`toggleTheme` in `core.js` writing `document.documentElement.dataset.theme`, the OS-change listener not overriding a stored choice, and the graph re-reading its canvas palette on `themechange` - executing the switch under a fake DOM in node, because a source pin cannot tell a correct handler from one that always applies the OS value. `test_dashboard_ia` pins the shell's information architecture: one navigation DOM for the desktop sidebar and the mobile drawer, every surface offering its tabs exactly once with a page to switch to (chat checked in `chat_tab.html` because it is injected at runtime), the Service entry admin-gated in every surface, the two theme toggles in their real surfaces, the client filter as a content-level control, and the Clients master-detail, Setup sections, Service sub-tabs and Actions layouts. `test_dashboard_history` pins browser Back/Forward for followed record links and for tab/selection changes: source pins that the three `.link-content` badges carry `data-nav-kind`/`data-nav-id` and no inline `onclick` (while action controls and edit-mode badges stay outside that namespace), plus node execution of `core.js` under a fake DOM and history object for `captureSessionState`/`applySessionState` (the 22-key snapshot including `selectedClientId`/`selectedContextId`), `parseNavHash`/`recordHash`/the canonical view hash (`#record/...`, `#client/...`, `#context/...`, `#live/...`, `#tab/...`), seeding, one push per tab switch and repeated fact/diary selection, composite single pushes, muted loads/restore/boot, popstate/hashchange restore of clients, projects, live transcriptions and Service sub-tabs after async load, stale-generation guards and `#setup-*` anchors. `test_mobile_layout` remains the phone-layout suite (see above); the dashboard suites all read through `source_lookup`, so a pure move does not read as a deletion.

`test_docs_trees.py::DocTreeDriftTests` guards the lists nothing else guards:
the module tree in `README.md` and the suite count the README claims. Every
list in this repo that is maintained by hand drifts — a new module landed
without being added to the tree, and the README claimed 28 suites against 30
on disk — so the guard derives both sets from the directory
(`mem-mcp/*.py`, `mem-mcp/test_*.py`) rather than carrying a hand-written
list to keep in sync, which would drift in exactly the same way.

```bash
