# Monolith Refactor: `gui.py` and `dashboard.html` - Design

Date: 2026-12-21
Status: proposed

## Intent

Split the two largest files in the codebase into modules with obvious seams:

- `mem-mcp/src/mem_mcp/api/gui.py` - 5,343 lines, 128 routes on one
  `web_app`, plus the middleware chain, the auth ladder and every endpoint's
  logic.
- `mem-mcp/templates/dashboard.html` - 10,198 lines: ~1,000 lines of CSS,
  ~700 lines of HTML and ~8,400 lines of JavaScript in one shared scope
  (402 functions).

The point is **agent-friendliness and maintainability**: an agent (or a
person) changing the diary tab should read one 800-line file with a clear
owner, not carry a 10k-line monolith in context. That is the success
measure - not architectural elegance.

## Goals

1. Every resulting file has one clear owner (a tab, a domain of routes, or
   shared infrastructure) and is small enough to read whole.
2. Behavior is unchanged. This is a move, not a rewrite: no renames, no
   logic edits, no reordering that changes execution.
3. The full focused suite stays green after every step, and the dashboard
   is smoke-tested per tab.
4. The seams are documented (an index at the top of each entry file) so the
   next agent knows where things live.

## Non-goals

- No ES-module conversion of the dashboard JS (possible later, on top of
  these seams, once the split has proven itself).
- No bundler, build step, minifier or new frontend framework.
- No CSS renames or restyling.
- No test rewrites beyond what the moves force (see "Tests follow the code").
- No API changes: same routes, same responses, same template output.

## Anti-goals (this refactor fails if...)

- A test is weakened or deleted to make a move pass.
- A "while I'm here" fix changes behavior and hides inside the move diff.
- The dashboard renders differently in any tab.
- `gui.py` becomes a mere placeholder while a new giant appears somewhere
  else (the split must distribute, not relocate, the weight).

## Constraints

- No new dependencies.
- No `StaticFiles` mount exists in this app (deliberate); raw assets are
  served by explicit routes reading from `templates/` (pattern:
  `chat_manager._asset`, the `live-worklet.js` route). Follow that pattern.
- `server.py` is a shim putting `src/mem_mcp/{core,domain,api}` on
  `sys.path`; new modules in `api/` keep bare imports working.
- AGENTS.md conventions bind: modules go in their group's subdir; after
  changes run `py_compile`, the focused suites, `node --check` for JS and
  `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.
- Commits are moves: one commit per extracted module (or per coherent
  group), with `git diff --color-moved` readable.

## Approaches Considered

1. **Mechanical extraction (chosen).** Keep runtime semantics identical:
   FastAPI routers for `gui.py`; ordered classic `<script>` files sharing
   one global scope for the dashboard, plus Jinja partials and an external
   CSS file.
   - For: every step is verifiable (tests for Python, `node --check` +
     smoke for JS), diffs are reviewable moves, and the 2442-test suite
     guards the Python half.
   - Against: the JS keeps its shared scope, so boundaries are by
     convention (documented, not enforced).
2. **Full ES-module conversion.** Explicit imports/exports for the JS.
   - For: real boundaries.
   - Against: there are no JS tests - only a syntax check - so untangling
     402 functions' shared state is a large unverifiable change disguised
     as a refactor. Deferred.
3. **HTML-only split.** Partials and CSS out, leave the 8.4k JS inline.
   - For: trivially safe.
   - Against: doesn't fix the part that hurts. Rejected.

## The Design

### Phase 1: `gui.py` into routers (goes first - it is test-verifiable)

Target layout under `mem-mcp/src/mem_mcp/api/`:

| Module | Owns |
|---|---|
| `gui.py` (composition root, target ~600 lines) | `web_app` creation, middleware registration and `assert_middleware_order`, lifespan/startup, template environment, page routes (`/gui`, `/`, landing), asset routes, `include_router` calls, chat route registration |
| `deps.py` | `_user`, `_require_user`, `_require_admin`, `_user_table`, shared request helpers |
| `auth.py` | htpasswd/account verification, `resolve_bearer_token`, `_check_session_auth`, `McpAuthGuard`, login/logout/register/verify/google/whoami/PSK endpoints |
| `middleware.py` | `auth_guard`, `log_gui_requests`, `EndpointFilter`, strict-slash toggle |
| `routes_memories.py` | memory CRUD, duplicates, merge, search, categories |
| `routes_diary.py` | diary CRUD, mentions, people candidates, diary search |
| `routes_clients.py` | clients/contexts, roster, briefs, timelines |
| `routes_registers.py` | action items, deliverables, decisions |
| `routes_graph.py` | graph, neighbors, focus, connections, insights |
| `routes_admin.py` | admin users, consistency, repair, savepoints, backup/restore/status |
| `routes_sharing.py` | share links, grants, audit, landing |
| `routes_live.py` | live transcriptions, segments, corrections, ASR token, skills, WebSocket |

Rules:

- Each `routes_*.py` defines an `APIRouter` with the routes it owns,
  imported and included by `gui.py`. Route paths and response classes are
  copied verbatim.
- Direction of imports: `routes_* -> deps/domain modules`. Nothing imports
  `gui.py` (no cycles). `gui.py` imports routers, never the reverse.
- Pydantic request models move with the routes that use them; only models
  used by several modules go to `deps.py` (or `schemas.py`).
- `gui.py` keeps a **facade**: names that other modules or tests import
  from `gui` are re-exported there, so external imports keep working. The
  facade is temporary scaffolding, documented as such; updating callers is
  separate follow-up work.
- Middleware registration order is untouched: CORS -> session ->
  `log_gui_requests` -> `auth_guard` -> routes. Registration goes through
  one explicit sequence (an `install_middleware(app)` in `middleware.py`,
  called by `gui.py`, CORS -> session -> log -> auth_guard), not scattered
  decorators, so `test_auth_guard` can keep asserting the order - by
  parsing that one function's registration sequence rather than line
  numbers across files.
- Route order: moving routes into per-domain routers necessarily changes
  global registration order. Verification therefore requires a
  route-table equivalence check (same set of path/methods/name before and
  after) plus a no-shadowing guard test asserting no earlier route
  pattern matches a later route's concrete path. Chat route registration
  keeps its place in the include list.

### Phase 2: `dashboard.html` into partials, CSS and ordered scripts

Target layout under `mem-mcp/templates/`:

```
dashboard.html            entry template: head, asset tags, page includes,
                          corrections-panel include   (~150-250 lines)
dashboard.css             the current <style> block      (~1,000 lines)
partials/
  page-memories.html  page-diary.html  page-live.html  page-graph.html
  page-clients.html   page-actions.html page-setup.html page-service.html
  corrections.html    (the ASR panel, outside every .page)
js/
  core.js      shared globals, session state, api helpers, toast, switchTab,
               SSE dispatch, markdown editor  (loads FIRST)
  status.js    status widget, models panel, status SSE
  memories.js  diary.js  live.js  graph.js  clients.js  actions.js
  admin.js     (setup + service + users + consistency)
```

Rules:

- **One shared scope, classic scripts, explicit order** in
  `dashboard.html`. No `type="module"`.
- **Load-time rule.** `core.js` owns every executable top-level statement
  (session load, `marked.use`, event-listener wiring, ...) in its current
  relative order, and its load-time code may reference only bindings it
  declares itself. Later files may declare their own top-level state
  (`let currentDiaryId = null`), but nothing may read it at load time -
  `let` does not hoist across scripts, so a violation is a TDZ
  `ReferenceError` that `node --check` cannot catch. This is the one
  invariant that keeps the split behavior-neutral - document it at the
  top of each JS file.
- Each js file starts with a 3-line index comment: what it owns and which
  globals it expects from `core.js`.
- Serving: `dashboard.css` and `js/*.js` are rendered through the existing
  Jinja environment with the dashboard context (the JS embeds
  `{{BASE_URL}}`, `{{MERGE_MAX_CLUSTER}}`, `{{PSK_PREFIX}}`, `{{MCP_URL}}`
  and `{{SESSION_MAX_AGE_DAYS}}`), so the moved text stays byte-identical
  and no logic edit is needed. The route is a whitelisted name ->
  template map, never a path built from user input.
- Extraction order: CSS -> HTML partials -> `core.js` -> one tab per
  commit, each with `node --check` and the relevant manual smoke step.
- Jinja includes use the existing mechanism (`dashboard.html` already
  includes `chat_tab.html`).

### Tests Follow the Code (both phases)

Several suites read the monoliths as **source text** and lift functions
by name - `test_auth_guard` lifts `resolve_bearer_token`/`McpAuthGuard`
from `gui.py`; `test_live_notes`, `test_share_endpoints`,
`test_llm_reliability` read `dashboard.html` for JS bodies. When a
function moves, the test's lookup moves with it:

- Add one small shared helper that resolves a named function across the
  dashboard JS sources (and one for the api modules), so tests keep
  pinning the same property without hard-coding a file path.
- A test may change its *lookup path*, never its *assertions*. Lookup
  path covers everything about *where* a test reads from: named-function
  lift, positional script-block slices, marker-based `_between` slices,
  literal decorator asserts, `<style>` regexes, AST lift-by-name. If the
  same property cannot be asserted after the move, stop and report it -
  that is a design flaw, not a test to relax.

### Verification

- `gui.py`: after each router extraction, `py_compile` plus the focused
  suites (auth guard, sessions, sharing, share endpoints, google auth,
  registration, live notes, live transcript, asr corrections, docs
  trees, ...). Full focused suite before each phase completes.
- Dashboard: `node --check` each file; the focused suite (the frontend
  tests pin template content); then a manual smoke checklist per tab
  (memories, diary, live, graph, clients, actions, setup, service, chat)
  in the browser.
- Final: full focused suite green on the branch, then a merge to `main`.

## What Is Left to the Builder

- Exact function-to-file assignment for the JS (guided by the existing
  section banners; the tab list above is the intended owner map).
- Where the rendered-asset route for `dashboard.css` / `js/*.js` lives
  (`gui.py` or a small `assets.py`).
- Names of the test helper(s) and their location.
- Commit granularity within the stated "one move per commit" rule.

## Risks

- Interleaved JS: functions for one tab are sometimes scattered across the
  script (diary helpers appear in several regions). Moving a function to
  its tab's file is safe in the shared scope; the top-level-side-effects
  rule is what protects against the one real hazard (initialisation
  order).
- Source-reading tests are the main breakage vector - they must be updated
  per move, not batched at the end, so a failure always points at the move
  that caused it.
- Review fatigue: a 10k-line move is unreviewable as one diff; one tab per
  commit with `--color-moved` keeps it honest.
