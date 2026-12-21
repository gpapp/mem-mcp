# dashboard.html Split Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split `mem-mcp/templates/dashboard.html` (10,198 lines: ~1,000 CSS, ~700 HTML, ~8,400 JS in one shared scope) into an entry template, a CSS file, Jinja partials and ordered classic scripts sharing one scope, with zero behavior change.

**Architecture:** `dashboard.html` keeps the head, nav and includes. Pages become `partials/*.html` (the chat tab already proves the include mechanism). The inline `<style>` becomes `dashboard.css`, and the one `<script>` is cut into ordered `js/*.js` files loaded as classic scripts - same shared scope, `core.js` first and the only file with load-time statements. CSS and JS are rendered through the existing Jinja environment with the dashboard context (the JS embeds `{{BASE_URL}}`, `{{MERGE_MAX_CLUSTER}}`, `{{PSK_PREFIX}}`, `{{MCP_URL}}`, `{{SESSION_MAX_AGE_DAYS}}`).

**Tech Stack:** Jinja2, vanilla JS (no build step), unittest.

**Spec:** `docs/superpowers/specs/2026-12-21-monolith-refactor-design.md` (Phase 2 section)

## Global Constraints

- Pure moves: no function renames, no logic edits, no CSS renames, no restyling. Moved text is byte-identical apart from the include/`<script src>`/`<link>` wiring.
- No bundler, build step, minifier or frontend framework. No ES modules (`type="module"` is forbidden in this plan).
- One shared scope for all JS: classic scripts only, loaded in the explicit order written in `dashboard.html`.
- **Load-time rule:** `core.js` owns every executable top-level statement (session load, `marked.use`, event-listener wiring, ...) in its current relative order, and its load-time code may reference only bindings it declares itself. Later files may declare their own top-level `let`/`const` state but nothing may read it at load time (`let` does not hoist across scripts: a violation is a TDZ `ReferenceError` that `node --check` cannot catch).
- Every moved line lands in exactly one file - proven per task by the coverage check (Task 6 introduces it), never assumed.
- No new dependencies. Bare imports in Python only; the JS/CSS files are served by a whitelisted name->template route, never a path built from user input.
- Tests may change *where* they read from, never *what* they assert.
- After every task: `node --check` each touched JS file, run the suites named in the task from `mem-mcp/` with `/data/opt/mem-mcp/.venv/bin/python3` (dotted names; `MEM_REGISTRATION_ENABLED=` neutralized), then `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.
- Every `js/*.js` file opens with a 3-line index comment: what it owns, which globals it expects from `core.js`, and the load-time rule restated in one line.
- One move per commit; `git diff --color-moved` (or `--color-moved-ws=allow-indentation-change`) must stay readable.

## Review Focus

- **A function a test lifts or slices by text** - after the move it lives in a different file; the test's lookup must follow it in the same commit or the suite goes red with "not found", hiding which move broke it.
- **Load-time statements in a later script** - a `let` initialized in a tab file but read by `core.js`'s load-time code throws an uncatchable TDZ error that `node --check` passes; only the load-time rule and the browser smoke catch it.
- **A line lost or duplicated in the cut** - the shared scope hides it until the browser hits it; the coverage check (concatenated JS == original script) is the guard.
- **Jinja constants in rendered JS** - serving the JS as a raw asset would ship `{{BASE_URL}}` literally and break `apiBase`, logout and PSK display; the asset route must render with the same context as the page.
- **`<style>` regexes and script-block indexers in tests** - `test_mobile_layout` regexes the inline style and `test_share_endpoints`/`test_live_notes` index `_script_blocks()`; both silently change meaning when the file layout changes.

---

### Task 1: Rendered-asset route and one dashboard context

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/gui.py`
- Test: `mem-mcp/tests/test_docs_trees.py` (or the suite that pins page routes), `mem-mcp/tests/test_env_wiring.py`

**Interfaces:**
- Produces: `dashboard_context(user_id: str) -> dict` (the exact context `get_gui` renders with, moved out of the route body); `GET /gui/dashboard.css` and `GET /gui/js/{name}` routes returning `text/css` / `application/javascript`, rendering the whitelisted template through `templates` with `dashboard_context`, `Cache-Control: no-cache`.
- The page route keeps its output byte-identical.

- [ ] **Step 1:** Read how `get_gui` builds its context (`ctx = _get_auth_context(request)` plus any extras) and list the keys the template uses.
- [ ] **Step 2:** Extract `dashboard_context(user_id)` into `gui.py` (same values, same source); `get_gui` calls it. No behavior change - the rendered page must compare identical before/after (save a copy of `GET /gui/` output from the venv-rendered template in the test).

```python
def dashboard_context(user_id: str) -> dict:
    """The one context dashboard.html, its partials, CSS and JS render with."""
```

- [ ] **Step 3:** Add the asset routes with a literal whitelist dict (`{"dashboard.css": "dashboard.css", "core.js": "js/core.js", ...}` - start empty or with the files that exist; each later task adds its entry in the same commit as the file). Unknown name -> 404. Render via `templates.get_template(entry).render(**dashboard_context(user_id))`.
- [ ] **Step 4:** Write a test that renders a whitelisted template through the route function and asserts a `{{BASE_URL}}`-style constant is substituted, and that an unknown name 404s.
- [ ] **Step 5:** Run `tests.test_env_wiring tests.test_docs_trees` and `py_compile`; commit `gui: render dashboard assets through the template environment`.

---

### Task 2: CSS to `dashboard.css`

**Files:**
- Create: `mem-mcp/templates/dashboard.css`
- Modify: `mem-mcp/templates/dashboard.html` (replace `<style>...</style>` with a `<link rel="stylesheet" href="dashboard.css">`), `mem-mcp/src/mem_mcp/api/gui.py` (whitelist entry)
- Test: `mem-mcp/tests/test_mobile_layout.py`

- [ ] Move lines 13-1026 verbatim into `dashboard.css` (the `<style>` tags stay behind as the `<link>`), register `dashboard.css` in the whitelist.
- [ ] Repoint `test_mobile_layout`'s `<style>(.*?)</style>` regex to read `dashboard.css` (where-only; every assertion unchanged).
- [ ] Run `tests.test_mobile_layout` plus the task-1 route test; commit `dashboard: extract the stylesheet into dashboard.css`.

---

### Task 3: Partial pages (memories, diary, live, graph)

**Files:**
- Create: `mem-mcp/templates/partials/page-memories.html`, `page-diary.html`, `page-live.html`, `page-graph.html`
- Modify: `mem-mcp/templates/dashboard.html` (replace each page div with `{% include "partials/page-<name>.html" %}`)

- [ ] Move each page's markup verbatim (the chat tab include inside the live page stays inside its partial).
- [ ] Verify: `tests.test_mobile_layout tests.test_auth_guard tests.test_docs_trees` (the suites that read template markup) - repoint a test's read only if it opened `dashboard.html` for the moved markup, via a concatenation that follows the includes (add `dashboard_source()` to `tests/source_lookup.py`: entry template + every `partials/*.html` + every `js/*.js`, so text lookups survive the split).
- [ ] Commit `dashboard: move four page sections into partials`.

---

### Task 4: Partial pages (clients, actions, setup, service)

Same as Task 3 for `page-clients.html`, `page-actions.html`, `page-setup.html`, `page-service.html`; commit `dashboard: move the remaining page sections into partials`.

---

### Task 5: Partial overlays and entry cleanup

**Files:**
- Create: `mem-mcp/templates/partials/corrections-overlay.html`, `partials/share-overlay.html`
- Modify: `mem-mcp/templates/dashboard.html`

- [ ] Move the corrections panel (after `</script>`, line ~10106, deliberately outside every `.page`) and the share overlay into partials; the entry template keeps head, nav, page includes, script tags and overlay includes in their current DOM order.
- [ ] Verify the rendered page is structurally identical (the tests that count elements/ids still pass; repoint where-only via `dashboard_source()` if they read the file text).
- [ ] Commit `dashboard: move the overlays into partials`.

---

### Task 6: `core.js` - shared scope, all load-time statements

**Files:**
- Create: `mem-mcp/templates/js/core.js`
- Modify: `mem-mcp/templates/dashboard.html` (inline script -> `<script src="js/core.js"></script>` plus empty `<script>` tags for later files), `mem-mcp/src/mem_mcp/api/gui.py` (whitelist)
- Test: `mem-mcp/tests/test_chat.py` (or a new `test_dashboard_split.py`)

**Interfaces:**
- Produces: the coverage test every later task re-runs: `concatenate js/*.js in the order of dashboard.html's <script src> tags == the original inline script text` (normalized to strip file-boundary comments), plus `every top-level function declared in the original script appears exactly once across the js files` (AST-free text scan, `^  (async )?function <name>`).

- [ ] Move the first chunk: from `marked.use` through `fmtEta` (pre-split lines ~1727-2508), the `initSSE`/`switchTab` block (~2696-2935), and the three Jinja constants `PSK_PREFIX`, `MCP_URL`, `SESSION_MAX_AGE_DAYS` (~5527-5529) into `core.js`, keeping their relative order (the consts go before any code that could read them at load time - they are read in handlers only, but their new position must be documented in the file header).
- [ ] Add the file-header index comment (owns / expects) stating the load-time rule.
- [ ] Write the coverage helper in a Python test (it guards every later move): build a `Counter` of non-blank lines from the original inline script (read once from the base commit and kept as a fixture under `mem-mcp/tests/fixtures/`, since git history is not available to a test), then per task assert `Counter(concatenated js/*.js lines) - Counter(original lines)` is empty - no invented or duplicated line - while `Counter(original) - Counter(concatenated)` shows the not-yet-moved remainder; the final task asserts the remainder is empty. Also count top-level `function` declarations per file against the original.
- [ ] `node --check mem-mcp/templates/js/core.js`; run the coverage test (per-task assertion above).
- [ ] Commit `dashboard: extract the shared core into js/core.js`.

Rulings: the JS split reorders nothing within a file; cross-file order is the `<script src>` order, which this task fixes once and later tasks only append to.

---

### Task 7: `status_ui.js`

- [ ] Move `modelTitle` through `unloadAllModels` (~2509-2695) verbatim into `js/status_ui.js`; add `<script src="js/status_ui.js"></script>` after `core.js`.
- [ ] `node --check`; coverage test; the suites that read the status widget code (repoint where-only via `dashboard_source()`); commit `dashboard: move the status widget into js/status_ui.js`.

---

### Task 8: `service_admin.js`

- [ ] Move `loadServiceData` through `loadWhoami` (~2936-3173), `loadAudit` (~3403-3430), the reclassify block `startReclassify` through `pollReclassify` (~4061-4133) and `fetchPSKs` through `applyBackupCompletion` (~5530-5868) into `js/service_admin.js`; load after `status_ui.js`.
- [ ] `node --check`; coverage; `tests.test_status_monitor tests.test_auth_guard` (repoint where-only); commit `dashboard: move service and admin UI into js/service_admin.js`.

---

### Task 9: `clients.js`

- [ ] Move `renderClientFilterSelect` through `_renderClientCard` (~3174-3402), `loadSharedWithMe` through the brief-phase helpers (~3431-3520), `createClient` through `renameContext` (~3914-4026) and the project-fill helpers `fillEpProjects` through `onDeClientChange` (~6449-6491) into `js/clients.js`.
- [ ] `node --check`; coverage; `tests.test_roster tests.test_briefing` (repoint where-only); commit `dashboard: move client UI into js/clients.js`.

---

### Task 10: `briefing_actions.js`

- [ ] Move `resyncBrief` through `completeActionItem` (~3521-3913) into `js/briefing_actions.js`.
- [ ] `node --check`; coverage; `tests.test_action_items tests.test_briefing`; commit `dashboard: move brief and action UI into js/briefing_actions.js`.

---

### Task 11: `live.js`

- [ ] Move the live section from the `── Live notes tab ──` banner through the separator before the PSK constants (~4134-5526) verbatim into `js/live.js`. This is the largest single move - do it as one range, not by function.
- [ ] `node --check`; coverage; `tests.test_live_notes tests.test_live_transcript tests.test_asr_corrections` (repoint where-only; the `_script_blocks()` indexers must now read `dashboard_source()`/the named js files - update their lookup, never their assertions); commit `dashboard: move the live tab into js/live.js`.

---

### Task 12: `fact_pane.js`

- [ ] Move `loadMemories` through `ensureDiaryEntries`-1 (~5869-7289) into `js/fact_pane.js` (memories list, fact pane, meta editor, link sections, menus, pane-link picker).
- [ ] `node --check`; coverage; `tests.test_mobile_layout tests.test_sharing_readpaths` (repoint where-only); commit `dashboard: move the memories list and fact pane into js/fact_pane.js`.

---

### Task 13: `diary.js`

- [ ] Move `loadDiary` through `renderDiaryDeliverables` (~7290-7790) and `stripDiaryActionSectionsForView` through `generateDuplicateDraft`-1 (~7980-8911) into `js/diary.js` (the corrections block in between belongs to Task 14).
- [ ] `node --check`; coverage; `tests.test_live_notes` (diary helpers lifted from the dashboard) repoint where-only; commit `dashboard: move the diary tab into js/diary.js`.

---

### Task 14: `corrections.js`

- [ ] Move `lcEsc` through `applyCorrections` (~7791-7979) into `js/corrections.js`.
- [ ] `node --check`; coverage; `tests.test_asr_corrections` (repoint where-only); commit `dashboard: move the corrections panel into js/corrections.js`.

---

### Task 15: `dedup.js`

- [ ] Move `renderDuplicateEmptyState` through `fdMergeCluster` (~8912-9198) into `js/dedup.js`.
- [ ] `node --check`; coverage; the dedup tests; commit `dashboard: move the deduplication UI into js/dedup.js`.

---

### Task 16: `graph.js`

- [ ] Move `loadGraph` through `escHtml` (~9199-9917) into `js/graph.js`.
- [ ] `node --check`; coverage; `tests.test_graph_scope` (repoint where-only); commit `dashboard: move the graph tab into js/graph.js`.

---

### Task 17: `sharing.js`

- [ ] Move `shareStatus` through `revokeShareGrant` (~9918-10105, the script tail) into `js/sharing.js`.
- [ ] `node --check`; coverage; `tests.test_share_endpoints tests.test_sharing_readpaths` (repoint where-only); commit `dashboard: move the sharing dialog into js/sharing.js`.

---

### Task 18: Coverage green, load-order check, docs, smoke, history

**Files:**
- Modify: `AGENTS.md`, `tasks.md`, `task_history.md`, `README.md` if its tree lists templates

- [ ] The coverage test now asserts full equality: concatenated `js/*.js` (in `<script src>` order) equals the original inline script, and every original top-level function appears exactly once. Fix any boundary line that drifted (a lost/duplicated line).
- [ ] Add a load-order test: parse `dashboard.html`'s `<script src>` list and assert `core.js` is first and every file in `js/` is listed exactly once.
- [ ] Run the full focused suite (the AGENTS.md list) - expected OK.
- [ ] Manual smoke checklist (browser, one line each): memories (list, select, edit, link), diary (list, month nav, edit, search), live (open list; do not start a recording), graph (load, panel, build mode), clients (card, filter, brief), actions, setup (skill list), service (users, savepoints), chat, corrections panel open/close, share dialog open.
- [ ] Update `AGENTS.md` (templates layout: `dashboard.html` entry, `dashboard.css`, `partials/`, `js/`), move the Monolith entry out of `tasks.md` into `task_history.md` (newest first, naming what shipped, the verification and the load-time rule), and commit `dashboard: finish the dashboard.html split - docs and coverage`.
