# GUI Layout Sidebars, Brief Split, and Broader History Navigation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Merge the memories and diary filter sidebars with a collapse that never hides the lists, make the client scope panel fill the screen and split 50/50 with its brief, and push browser-history entries for main tabs and content selections.

**Architecture:** Restructure the memories and diary partials/CSS into combined filter sidebars (`memories-sidebar` holds categories + ABCD; `diary-sidebar` holds calendar + entry list). Make the client detail chain a flex column so the open scope panel fills remaining height, and add a `has-brief` class that turns the panel into two flex 50% halves. Extend the existing `core.js` history helpers with a canonical view hash, a muted central `pushViewHistory()` writer called from tab/selection functions, and extended parse/restore for every hash form.

**Tech Stack:** Jinja HTML partials, plain CSS, classic browser JavaScript, Python `unittest` with a Node fake-DOM harness.

**Spec:** `docs/superpowers/specs/2026-12-25-gui-layout-sidebars-brief-split-design.md`

## Global Constraints

- No server route, API, nginx, or server-side behavior changes.
- No changes to brief job/SSE/fetching behavior beyond adding/removing the `has-brief` class and grouping its markup.
- One shared session snapshot: adding `selectedClientId` and `selectedContextId` makes it 22 keys and also affects localStorage because both use `captureSessionState()`.
- Keep the existing three `.link-content[data-nav-kind][data-nav-id]` record-link badges and their one-push behavior.
- No real-browser E2E or DB-backed loading; tests use the Node fake DOM and source/CSS pins already in the dashboard suites.
- Filter/search changes update localStorage only and never push history.
- Restore, boot, load-time auto-selection, and async refreshers never push history.
- Run dashboard tests from `mem-mcp`: `python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_split tests.test_dashboard_theme tests.test_dashboard_ia tests.test_mobile_layout`.
- After JS edits run `node --check` on the changed JS files, and run `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` before committing.

## Review Focus

- On a phone, collapsing a memories or diary filter must leave its list, search, and sort visible; `CollapsiblePanelsTests` pins the collapse selectors and sidebar markup.
- The diary is one sidebar column plus the detail pane; the entry list stays inside the sidebar and scrollable, with no `.diary-list-col` left; `DiarySidebarTests` (rewritten from `DiaryColumnOrderTests`) pins it.
- The clients scope panel fills remaining height without a fixed cap; with `has-brief` the brief and tab/panes wrapper each take 50% and scroll independently; a new brief or panel rebuild clears a stale `has-brief`; `ScopePanelFillTests` pins the CSS and source wiring.
- Tab switches and repeated fact/diary selections each push one history entry; composite link actions push once and restore/boot push zero; `HistoryPushTest` and `HistoryRestoreTest` cases pin both.
- Deep links to clients, projects, live transcriptions, and Service sub-tabs restore after async load with the right selection/detail state and no history writes; the new restore tests pin the await order and history call count.

---

### Task 1: Combined memories filter sidebar and collapse

**Files:**
- Modify: `mem-mcp/templates/partials/page-memories.html`
- Modify: `mem-mcp/templates/dashboard.css`
- Modify: `mem-mcp/templates/js/fact_pane.js`
- Test: `mem-mcp/tests/test_mobile_layout.py`

**Interfaces:**
- Consumes: existing `_applyMemoriesPanelState()` / `toggleMemoriesPanel()` in `fact_pane.js`; existing `#memories-panel-toggle`, `#categories-sidebar`, `#alphabet-filter`, `#memories-list`, `#sort-order`, `#search-query` ids.
- Produces: `#memories-filters` on `.memories-sidebar`; `#memories-panel-toggle` remains in `.memories-list-col` with `aria-controls="memories-filters"`; `#alphabet-filter` lives inside `.memories-sidebar`.

- [ ] **Step 1: Write the failing tests**

In `mem-mcp/tests/test_mobile_layout.py` replace the memories assertions in `CollapsiblePanelsTests` with pins on the new structure:

```python
def test_memories_categories_and_abc_share_one_filter_sidebar(self):
    memories = SOURCE.split('<div class="memories-layout">')[1].split('<div class="diary-layout">')[0]
    sidebar = memories.split('<div class="memories-sidebar"')[1].split('<div class="memories-list-col"')[0]
    self.assertIn('id="memories-filters"', sidebar)
    self.assertIn('id="categories-sidebar"', sidebar)
    self.assertIn('id="alphabet-filter"', sidebar)
    self.assertNotIn('id="alphabet-filter"', memories.split('<div class="memories-list-col"')[1])

def test_memories_toggle_leaves_search_sort_and_list_visible(self):
    merged = _decls(self.base, "#page-memories.panel-collapsed .memories-sidebar")
    self.assertIn("display: none", merged)
    for selector in ("#page-memories.panel-collapsed #sort-order",
                     "#page-memories.panel-collapsed #memories-list"):
        with self.subTest(selector=selector):
            self.assertNotIn("display: none", _decls(self.base, selector))
    toggle = re.search(r'<button[^>]*id="memories-panel-toggle"[^>]*>.*?</button>', SOURCE, re.S)
    self.assertIsNotNone(toggle)
    self.assertIn('aria-controls="memories-filters"', toggle.group(0))
    self.assertIn("Filters", toggle.group(0))
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout.CollapsiblePanelsTests`
Expected: FAIL because `#memories-filters` is absent and collapsed CSS hides `#sort-order`/`#memories-list`.

- [ ] **Step 3: Implement the memories layout**

In `page-memories.html`:
- Add `id="memories-filters"` to `.memories-sidebar`.
- Move only `#alphabet-filter` into `.memories-sidebar`: keep Categories heading + `#categories-sidebar`, then an "A–Z" heading-like label and `#alphabet-filter`.
- Keep `#memories-panel-toggle` in `.memories-list-col` (not inside the filter sidebar) so it stays visible when collapsed: place it in a `.filter-toggle-row` above `#memories-list`; set its visible label to `Filters` and `aria-controls="memories-filters"`.
- Keep `#search-query`, `#sort-order`, and `#memories-list` in `.memories-list-col`.

In `dashboard.css`:
- Make `.memories-sidebar` one scrollable filter column (`overflow-y: auto` or keep `overflow: hidden` with its children scrolling; the collapse target is the whole sidebar).
- Delete the collapsed selectors `#page-memories.panel-collapsed #sort-order`, `#page-memories.panel-collapsed #alphabet-filter`, `#page-memories.panel-collapsed #memories-list`, and `#page-memories.panel-collapsed.search-active #memories-list`; keep only `#page-memories.panel-collapsed .memories-sidebar { display: none; }`.
- Add `.filter-toggle-row` / relabeled twistie styling if needed; keep the existing `.twistie` rules.
- In the mobile block, keep `.memories-list-col` bounded/scrollable and give `.memories-sidebar` a bounded scroll region (e.g. `max-height: 40vh; overflow-y: auto;`); default collapsed on phone remains `_navIsMobile()`.

In `fact_pane.js`:
- No behavior change needed to `_applyMemoriesPanelState()` unless the obsolete `search-active` class is left; keep toggling `panel-collapsed` and `aria-expanded`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout.CollapsiblePanelsTests tests.test_dashboard_ia tests.test_dashboard_split`
Expected: PASS (update any other memories-layout pin only if it intentionally pinned the old sidebar position).

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/partials/page-memories.html mem-mcp/templates/dashboard.css mem-mcp/templates/js/fact_pane.js mem-mcp/tests/test_mobile_layout.py
git commit -m "merge memories categories and ABC into one collapsible filter sidebar"
```

---

### Task 2: One diary sidebar with calendar and entries

**Files:**
- Modify: `mem-mcp/templates/partials/page-diary.html`
- Modify: `mem-mcp/templates/dashboard.css`
- Modify: `mem-mcp/templates/js/diary.js`
- Test: `mem-mcp/tests/test_mobile_layout.py`

**Interfaces:**
- Consumes: existing `#diary-panel-toggle`, `#diary-month-pager`, `#diary-month-dates`, `#diary-search-input`, `#diary-dates-list`, `.diary-list-head`; `_applyDiaryPanelState()` / `toggleDiaryPanel()`.
- Produces: one `.diary-sidebar` (calendar section then entries header/search/list) and `.diary-main`, with no `.diary-list-col`.

- [ ] **Step 1: Write the failing tests**

Rewrite `DiaryColumnOrderTests` (and adjust `CollapsiblePanelsTests` diary assertions) in `test_mobile_layout.py`:

```python
class DiarySidebarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = _declarations(_base_css())

    def test_diary_has_one_sidebar_then_detail(self):
        layout = SOURCE.split('<div class="diary-layout">')[1].split('<div id="page-graph"')[0]
        self.assertIn('class="diary-sidebar"', layout)
        self.assertLess(layout.find('class="diary-sidebar"'), layout.find('class="diary-main"'))
        self.assertNotIn('class="diary-list-col"', SOURCE)
        self.assertNotIn(".diary-list-col", _base_css())

    def test_diary_sidebar_holds_calendar_and_entries(self):
        sidebar = SOURCE.split('<div class="diary-layout">')[1].split('class="diary-main"')[0]
        for needed in ('id="diary-month-pager"', 'id="diary-month-dates"',
                       'class="diary-list-head"', 'id="diary-search-input"',
                       'id="diary-dates-list"'):
            self.assertIn(needed, sidebar)
        self.assertLess(sidebar.find('id="diary-month-dates"'), sidebar.find('class="diary-list-head"'))
        self.assertLess(sidebar.find('class="diary-list-head"'), sidebar.find('id="diary-search-input"'))
        self.assertLess(sidebar.find('id="diary-search-input"'), sidebar.find('id="diary-dates-list"'))

    def test_collapsed_diary_hides_only_calendar(self):
        for selector in ("#page-diary.panel-collapsed .diary-month-pager",
                         "#page-diary.panel-collapsed .diary-month-dates"):
            self.assertIn("display: none", _decls(self.base, selector))
        for selector in ("#page-diary.panel-collapsed #diary-dates-list",
                         "#page-diary.panel-collapsed .diary-sidebar"):
            self.assertNotIn("display: none", _decls(self.base, selector))
```

Also pin `.diary-sidebar` desktop width 340px, `#diary-dates-list` flex/overflow inside it, `.diary-main` flex 1 min-width 0, and in the mobile block only `.diary-sidebar` / `.diary-main` order rules plus a bounded scrollable `.diary-sidebar`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout.DiarySidebarTests tests.test_mobile_layout.CollapsiblePanelsTests`
Expected: FAIL because `.diary-list-col` exists and collapse hides the list.

- [ ] **Step 3: Implement the merged diary sidebar**

In `page-diary.html`:
- Remove `.diary-list-col`; move `.diary-list-head`, `.diary-search-box`, and `#diary-dates-list` into `.diary-sidebar` below `#diary-month-dates`.
- Keep `.diary-sidebar-header` with `#diary-panel-toggle` and change its `aria-controls` to `"diary-month-pager diary-month-dates"` (do not include `#diary-dates-list`).
- Order in sidebar: header/twistie, `#diary-month-pager`, `#diary-month-dates`, `.diary-list-head`, `.diary-search-box`, `#diary-dates-list`.

In `dashboard.css`:
- Set `.diary-sidebar` width to `340px`; delete `.diary-list-col` rules and the old `.diary-list-col` collapse/search-active rules.
- Keep `#diary-dates-list { flex: 1 1 0; overflow-y: auto; min-height: 0; }` inside `.diary-sidebar`.
- Collapse rules hide only `#page-diary.panel-collapsed .diary-month-pager` and `... .diary-month-dates`.
- Mobile: remove `.diary-list-col` selectors/order; give `.diary-sidebar` a bound (e.g. `max-height: 60vh; overflow-y: auto;`) and order 1, `.diary-main` order 2; release `#diary-dates-list` inner scroll (`flex: 0 0 auto; overflow-y: visible; min-height: auto;`) as before.

In `diary.js`:
- Keep `_applyDiaryPanelState()` toggling `panel-collapsed` and `aria-expanded`; no list-hiding behavior.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout tests.test_dashboard_ia tests.test_dashboard_history`
Expected: PASS after updating any old three-column/sidebar pins intentionally.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/partials/page-diary.html mem-mcp/templates/dashboard.css mem-mcp/templates/js/diary.js mem-mcp/tests/test_mobile_layout.py
git commit -m "merge diary calendar and entries into one collapsible sidebar"
```

---

### Task 3: Client scope panel fills height and splits 50/50 with brief

**Files:**
- Modify: `mem-mcp/templates/dashboard.css`
- Modify: `mem-mcp/templates/js/briefing_actions.js`
- Modify: `mem-mcp/templates/js/clients.js`
- Test: `mem-mcp/tests/test_mobile_layout.py`
- Test: `mem-mcp/tests/test_briefing.py`

**Interfaces:**
- Consumes: `.scope-items-panel` (`#scope-items-cli-...` / `#scope-items-ctx-...`) built by `toggleScopeItems()`; `#scope-brief-body` written by `renderBriefResult()`; `#scope-brief-status`; `_switchScopeTab()`; `showScopeBrief()`.
- Produces: `.scope-brief-block`, `.scope-tabs-panes` wrapper, `.scope-brief-status`, `.scope-brief-body` classes; `has-brief` on the `.scope-items-panel` when the brief body is rendered; CSS fill/50-50 rules.

- [ ] **Step 1: Write the failing tests**

Add `ScopePanelFillTests` in `test_mobile_layout.py`:

```python
class ScopePanelFillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = _declarations(_base_css())

    def test_clients_main_lets_the_detail_fill(self):
        main = _decls(self.base, ".clients-main")
        self.assertIn("overflow: hidden", main)
        detail = _decls(self.base, "#client-detail")
        self.assertIn("flex: 1 1 0", detail)
        self.assertIn("min-height: 0", detail)

    def test_scope_panel_fills_without_a_fixed_cap(self):
        panel = _decls(self.base, ".scope-items-panel.open")
        self.assertIn("display: flex", panel)
        self.assertIn("flex-direction: column", panel)
        self.assertIn("flex: 1 1 0", panel)
        self.assertIn("min-height: 0", panel)
        self.assertNotIn("max-height: 320px", _decls(self.base, ".scope-items-panel"))
        tabs = _decls(self.base, ".scope-tabs-panes")
        self.assertIn("flex: 1 1 0", tabs)
        self.assertIn("min-height: 0", tabs)
        pane = _decls(self.base, ".scope-pane")
        self.assertIn("overflow-y: auto", pane)

    def test_brief_rendered_splits_brief_and_tabs_50_50(self):
        brief = _decls(self.base, ".scope-items-panel.open.has-brief .scope-brief-block")
        self.assertIn("flex: 1 1 50%", brief)
        self.assertIn("min-height: 0", brief)
        tabs = _decls(self.base, ".scope-items-panel.open.has-brief .scope-tabs-panes")
        self.assertIn("flex: 1 1 50%", tabs)
        self.assertIn("min-height: 0", tabs)

    def test_scope_markup_uses_wrapper_and_css_sizing(self):
        actions = source_lookup.read("templates/js/briefing_actions.js")
        clients = source_lookup.read("templates/js/clients.js")
        self.assertIn('class="scope-brief-block"', actions)
        self.assertIn('class="scope-tabs-panes"', actions)
        self.assertIn('class="scope-brief-status"', actions)
        self.assertIn('class="scope-brief-body"', actions)
        self.assertNotIn("max-height:10rem", actions)
        self.assertIn("classList.add('has-brief')", clients)
        self.assertIn("classList.remove('has-brief')", clients)
        self.assertIn("classList.remove('has-brief')", actions)
```

In `test_briefing.py`, keep `self.assertIn("briefHtml +", panel)` and add the new class assertions if not covered above.

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout.ScopePanelFillTests tests.test_briefing`
Expected: FAIL because the panel has `max-height: 320px`, `.clients-main` scrolls, and `has-brief` does not exist.

- [ ] **Step 3: Implement the fill and 50/50 layout**

In `dashboard.css`:
- Desktop `.clients-main`: change `overflow-y: auto` to `overflow: hidden`; keep flex column.
- `#client-detail`: `flex: 1 1 0; min-height: 0;`.
- Active items tab panel: `.client-tab-panel[data-tab="items"]:not([hidden]) { display: flex; flex-direction: column; flex: 1 1 0; min-height: 0; }`.
- `.scope-items-panel`: remove `max-height: 320px; overflow-y: auto;`; `.scope-items-panel.open { display: flex; flex-direction: column; flex: 1 1 0; min-height: 0; overflow: hidden; }`.
- Add:
  - `.scope-brief-block { flex: 0 0 auto; padding: .35rem .4rem; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0; }`
  - `.scope-brief-status { font-size: .8rem; color: var(--muted); margin-bottom: .4rem; max-height: 10rem; overflow-y: auto; flex: 0 0 auto; }`
  - `.scope-brief-body { font-size: .84rem; margin-bottom: .5rem; min-height: 0; overflow-y: auto; }`
  - `.scope-tabs-panes { display: flex; flex-direction: column; flex: 1 1 0; min-height: 0; overflow: hidden; }`
  - `.scope-panes { display: flex; flex-direction: column; flex: 1 1 0; min-height: 0; overflow: hidden; }`
  - `.scope-pane { flex: 1 1 0; min-height: 0; overflow-y: auto; }`
  - `.scope-items-panel.open.has-brief .scope-brief-block { flex: 1 1 50%; min-height: 0; }`
  - `.scope-items-panel.open.has-brief .scope-brief-block #scope-brief-inline { display: flex; flex-direction: column; flex: 1 1 0; min-height: 0; }`
  - `.scope-items-panel.open.has-brief .scope-brief-body { flex: 1 1 0; min-height: 0; overflow-y: auto; }`
  - `.scope-items-panel.open.has-brief .scope-tabs-panes { flex: 1 1 50%; min-height: 0; display: flex; flex-direction: column; overflow: hidden; }`
  - Keep `.scope-tabs { flex: 0 0 auto; }`.
- Mobile block (<=900px): relax desktop fixed heights so the detail scrolls naturally: `#client-detail { flex: 0 0 auto; min-height: auto; }`, `.client-tab-panel[data-tab="items"]:not([hidden]) { flex: 0 0 auto; min-height: auto; }`, `.scope-items-panel.open { flex: 0 0 auto; min-height: auto; overflow: visible; }`, `.scope-tabs-panes, .scope-panes { flex: 0 0 auto; min-height: auto; overflow: visible; }`, `.scope-pane { overflow-y: visible; }`, and reset `has-brief` flex values to `flex: 0 0 auto`.

In `briefing_actions.js` `toggleScopeItems()`:
- Build `briefHtml` as `<div class="scope-brief-block">` containing `#scope-brief-inline` (with `#scope-brief-status` class `scope-brief-status` and `#scope-brief-body` class `scope-brief-body`, no inline sizing) and the existing Brief button.
- Build the tabs+panes as one `<div class="scope-tabs-panes">` wrapper around `.scope-tabs` and `.scope-panes`.
- Keep the assignment string starting with `briefHtml +` so `test_briefing` keeps working.
- On rebuild/fetch start, remove `has-brief` from the panel (`panel.classList.remove('has-brief')`).
- In `showScopeBrief()`, when starting a new brief for the panel, remove `has-brief` from the closest `.scope-items-panel` before clearing/status reset.

In `clients.js`:
- In `renderBriefResult(data)`, after setting `#scope-brief-body` HTML, find the closest `.scope-items-panel` and add `has-brief`.
- In `_closeScopeBrief()`, remove `has-brief` from the closest panel / any open `.scope-items-panel.has-brief` so closing or restarting clears the stale split.
- Ensure `renderBriefResult` works when body element exists; guard null.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_mobile_layout.ScopePanelFillTests tests.test_mobile_layout tests.test_briefing tests.test_roster`
Expected: PASS (the existing roster/briefing source pins still match).

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/dashboard.css mem-mcp/templates/js/briefing_actions.js mem-mcp/templates/js/clients.js mem-mcp/tests/test_mobile_layout.py mem-mcp/tests/test_briefing.py
git commit -m "fill client scope panel and split it 50/50 with a rendered brief"
```

---

### Task 4: Extend history snapshot and hash vocabulary

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Modify: `mem-mcp/templates/js/clients.js`
- Test: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: `captureSessionState()` / `applySessionState()`; `parseNavHash()`; `recordHash()`; existing `SERVICE_TABS`, `LIVE_TABS`.
- Produces: 22-key session snapshot; `parseNavHash()` returning `{kind:'fact',id}`, `{kind:'diary',id}`, `{kind:'client',id}`, `{kind:'context',id}`, `{kind:'live',id,tab}`, or `{kind:'tab',tab,sub}`; `_canonicalViewHash(state)` in `core.js`.

- [ ] **Step 1: Write the failing tests**

In `test_dashboard_history.py`:
- Add `"selectedClientId", "selectedContextId"` to `EXPECTED_STATE_KEYS`.
- Extend `test_apply_session_state_restores_globals_and_inputs` snapshot and expected state with `selectedClientId: 'c1'`, `selectedContextId: 'ctx1'`.
- Add:

```python
def test_parse_nav_hash_accepts_tab_and_selection_hashes(self):
    out = _run_node(r"""
out.parsed = [
  '#client/c1', '#context/ctx1', '#live/lt1', '#live/lt1/notes',
  '#tab/diary', '#tab/clients', '#tab/service/backup', '#tab/live/notes',
  '#client/a%20b'
].map(parseNavHash);
out.rejected = [
  '#tab/unknown', '#tab/service', '#tab/service/gone', '#tab/live/gone',
  '#live/lt1/gone', '#client/', '#context/', '#tab/memories/extra'
].map(parseNavHash);
""")
    self.assertEqual(out["parsed"], [
        {"kind": "client", "id": "c1"},
        {"kind": "context", "id": "ctx1"},
        {"kind": "live", "id": "lt1", "tab": "transcription"},
        {"kind": "live", "id": "lt1", "tab": "notes"},
        {"kind": "tab", "tab": "diary", "sub": None},
        {"kind": "tab", "tab": "clients", "sub": None},
        {"kind": "tab", "tab": "service", "sub": "backup"},
        {"kind": "tab", "tab": "live", "sub": "notes"},
        {"kind": "client", "id": "a b"},
    ])
    self.assertEqual(out["rejected"], [None] * 8)

def test_canonical_view_hash_covers_tabs_and_selections(self):
    out = _run_node(r"""
const base = captureSessionState();
const h = (patch) => _canonicalViewHash(Object.assign({}, base, patch));
out.hashes = {
  memories: h({activeTab: 'memories', selectedFactId: null}),
  fact: h({activeTab: 'memories', selectedFactId: 'f a'}),
  diary: h({activeTab: 'diary', activeDiaryId: 'd1'}),
  diaryTab: h({activeTab: 'diary', activeDiaryId: null}),
  clients: h({activeTab: 'clients', selectedClientId: null, selectedContextId: null}),
  client: h({activeTab: 'clients', selectedClientId: 'c1', selectedContextId: null}),
  context: h({activeTab: 'clients', selectedClientId: 'c1', selectedContextId: 'ctx1'}),
  liveTab: h({activeTab: 'live', liveTab: 'notes', activeLiveTranscriptionId: null}),
  live: h({activeTab: 'live', liveTab: 'transcription', activeLiveTranscriptionId: 'lt1'}),
  liveNotes: h({activeTab: 'live', liveTab: 'notes', activeLiveTranscriptionId: 'lt1'}),
  service: h({activeTab: 'service', serviceTab: 'backup'}),
  graph: h({activeTab: 'graph'}),
};
""")
    self.assertEqual(out["hashes"], {
        "memories": "#tab/memories",
        "fact": "#record/fact/f%20a",
        "diary": "#record/diary/d1",
        "diaryTab": "#tab/diary",
        "clients": "#tab/clients",
        "client": "#client/c1",
        "context": "#context/ctx1",
        "liveTab": "#tab/live/notes",
        "live": "#live/lt1",
        "liveNotes": "#live/lt1/notes",
        "service": "#tab/service/backup",
        "graph": "#tab/graph",
    })
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history.HistoryStateTest tests.test_dashboard_history.HistoryPushTest`
Expected: FAIL because the snapshot has 20 keys, new hashes parse as `None`, and `_canonicalViewHash` is undefined.

- [ ] **Step 3: Implement snapshot and hash helpers**

In `core.js`:
- Declare `let selectedClientId = null;` and `let selectedContextId = null;` in the state block near `selectedFactId`; remove the duplicate declarations from `clients.js`.
- Add both keys to `captureSessionState()` and restore both in `applySessionState()`.
- Define `const NAV_TABS = ['memories', 'diary', 'live', 'chat', 'graph', 'clients', 'setup', 'service'];`.
- Extend `parseNavHash(hash)` (with safe `decodeURIComponent`):
  - `#record/fact/<id>` / `#record/diary/<id>` -> existing object shape.
  - `#client/<id>` -> `{kind:'client', id}`.
  - `#context/<id>` -> `{kind:'context', id}`.
  - `#live/<id>` -> `{kind:'live', id, tab:'transcription'}`; `#live/<id>/<liveTab>` accepted only when `liveTab` is in `LIVE_TABS`.
  - `#tab/<tab>` -> `{kind:'tab', tab, sub:null}` only when `tab` is in `NAV_TABS`; reject `#tab/service` and `#tab/live` without a valid sub-tab; `#tab/service/<sub>` requires `SERVICE_TABS`, `#tab/live/<sub>` requires `LIVE_TABS`; no extra path segments.
- Add `_canonicalViewHash(state)` exactly per the mapping pinned in the test: memories fact or `#tab/memories`; diary entry or `#tab/diary`; clients context > client > `#tab/clients`; live selected `#live/<id>` (append `/<liveTab>` only when not `transcription`) or `#tab/live/<liveTab>`; service `#tab/service/<serviceTab>`; other tabs `#tab/<tab>`. Encode ids with `encodeURIComponent`.
- Keep `recordHash(kind, id)` unchanged.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js mem-mcp/templates/js/clients.js mem-mcp/tests/test_dashboard_history.py
git commit -m "extend session state and view hashes for tabs and selections"
```

---

### Task 5: Push history on tab switches and content selections

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Modify: `mem-mcp/templates/js/fact_pane.js`
- Modify: `mem-mcp/templates/js/diary.js`
- Modify: `mem-mcp/templates/js/clients.js`
- Modify: `mem-mcp/templates/js/live.js`
- Modify: `mem-mcp/templates/js/service_admin.js`
- Modify: `mem-mcp/templates/js/graph.js`
- Test: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: `_canonicalViewHash(state)`, `captureSessionState()`, `parseNavHash()`.
- Produces: `let _historySuppress`, `let _historyEntryHash`, `_muteHistory(fn)`, `_muteHistoryAsync(fn)`, `pushViewHistory()`; `switchTab(tab, opts)`, `selectFact(id, opts)`, `selectDiaryEntry(id, opts)` accepting `{history:false}`; `openLiveTranscription(id, opts)` pushing only for non-background/non-silent; `switchLiveTab(tab, opts)` pushing unless `silent`/`history:false`.

- [ ] **Step 1: Write the failing tests**

In `test_dashboard_history.py`:
- Update existing node setup if needed so `switchTab`/`selectFact` tests isolate push behavior; add:

```python
def test_tab_switches_and_repeated_selections_push_once_per_view(self):
    out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
loadGraph = async () => {};
loadClients = async () => {};
loadLiveLanguages = async () => {};
loadLive = async () => {};
loadPSKs = async () => {};
loadAsrToken = async () => {};
seedHistoryState();
__historyCalls.length = 0;
switchTab('diary');
switchTab('diary');
activeTab = 'memories'; selectedFactId = 'f1'; pushViewHistory();
selectedFactId = 'f2'; pushViewHistory();
selectedFactId = 'f2'; pushViewHistory();
out.urls = __historyCalls.map(c => [c[0], c[2]]);
""")
    self.assertEqual(out["urls"], [
        ["pushState", "#tab/diary"],
        ["pushState", "#record/fact/f1"],
        ["pushState", "#record/fact/f2"],
    ])

def test_composite_navigation_is_muted_then_pushes_once(self):
    out = _run_node(r"""
seedHistoryState();
__historyCalls.length = 0;
_muteHistory(() => {
  activeTab = 'diary';
  activeDiaryId = 'd9';
  pushViewHistory();
});
pushViewHistory();
out.calls = __historyCalls;
""")
    self.assertEqual([c[2] for c in out["calls"]], ["#record/diary/d9"])
    self.assertEqual(out["calls"][0][1]["activeDiaryId"], "d9")

def test_selection_and_tab_call_sites_push_and_loads_do_not(self):
    fact_pane = source_lookup.read("templates/js/fact_pane.js")
    diary = source_lookup.read("templates/js/diary.js")
    clients = source_lookup.read("templates/js/clients.js")
    live = source_lookup.read("templates/js/live.js")
    service = source_lookup.read("templates/js/service_admin.js")
    core = CORE
    self.assertIn("pushViewHistory()", fact_pane[fact_pane.index("function selectFact"):fact_pane.index("function clearFactPane")])
    self.assertIn("pushViewHistory()", diary[diary.index("function selectDiaryEntry"):diary.index("function clearDiaryView")])
    self.assertIn("pushViewHistory()", clients[clients.index("function selectClient"):clients.index("function clientBack")])
    self.assertIn("pushViewHistory()", live[live.index("async function openLiveTranscription"):live.index("function renderLiveWorkspace")])
    self.assertIn("pushViewHistory()", live[live.index("function switchLiveTab"):live.index("// Live transcription key")])
    self.assertIn("pushViewHistory()", service[service.index("function switchServiceTab"):service.index("function switchServiceTab") + 1200])
    self.assertIn("pushViewHistory()", core[core.index("function switchTab"):core.index("function showFactInMemories")])
    self.assertIn("selectFact(selectedFactId, {history:false})", fact_pane)
    self.assertIn("selectDiaryEntry(activeDiaryId, {history:false})", diary)
    self.assertIn("selectDiaryEntry(diaryEntries[0].id, {history:false})", diary)
    self.assertIn("pushViewHistory()", core[core.index("function handleNavClick"):core.index("let _historyRestoreToken")])
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history.HistoryPushTest`
Expected: FAIL because no push helper or call-site pushes exist.

- [ ] **Step 3: Implement the central writer and wire call sites**

In `core.js`:
- Add `let _historySuppress = 0;` and `let _historyEntryHash = null;`.
- Implement sync and async mute helpers and `pushViewHistory()`: no-op when `_historySuppress > 0`; compute `state = captureSessionState()` and `hash = _canonicalViewHash(state)`; if `hash === _historyEntryHash` return; `history.pushState(state, '', hash)` in try/catch; on success set `_historyEntryHash = hash`.
- In `seedHistoryState()`, set `_historyEntryHash = _canonicalViewHash(captureSessionState())` and keep the `replaceState(..., location.href)` behavior.
- `switchTab(tab, opts)` pushes at the end unless `opts && opts.history === false`.
- In `init()`, call `_muteHistory(() => switchTab(activeTab));` so boot does not push.
- `handleNavClick()`: keep existing awaits/cancel; wrap the `jumpToMemory`/`switchTab`+`selectDiaryEntry` mutation in `_muteHistory(...)`; stamp `selectedFactId` as today; replace the direct `history.pushState(...)` with `pushViewHistory()`.
- `showFactInMemories(id)`: mutate under `_muteHistory`, then `pushViewHistory()`.
- `startFactEditById(id)`: same mute + push, then `await startFactEdit(id)`.
- `goToDiaryDate(dateStr)`: mute the initial `switchTab('diary')`; inside the existing 150 ms callback mute the filter/render/selection work, then `pushViewHistory()`.
- `jumpToMemory(targetId)` in `fact_pane.js`: mute the switch/filter/render block, stamp `selectedFactId = targetId`, call `pushViewHistory()` before scheduling the timer; keep the timer's `selectFact(targetId);` call unchanged (the same hash makes it a no-op).
- `openInGraph` already calls `switchTab('graph')`, which pushes the tab entry; do not add another push for graph-node focus.

In `fact_pane.js`:
- `selectFact(id, opts)` pushes at the end unless `opts && opts.history === false`.
- `loadMemories()` passes `{history:false}` when auto-selecting `selectedFactId`.
- `_show...`/related selection call sites that do `switchTab('diary'); selectDiaryEntry(r.id)` (around line 1282) must mutate under `_muteHistory(...)` then `pushViewHistory()`; grep all `switchTab(` call sites and apply this rule wherever a selection follows.

In `diary.js`:
- `selectDiaryEntry(id, opts)` pushes after `saveSessionState()` unless `opts && opts.history === false`.
- `loadDiary()` passes `{history:false}` for both auto-selection calls (`activeDiaryId` and first entry).
- No push for `onDiarySearch` or filter changes.

In `clients.js`:
- `selectClient(id)` and `selectContext(contextId, clientId)` each call `pushViewHistory()` after updating selection/rendering/detail-open.
- `loadClients()` does not push when re-rendering an existing selection.

In `live.js`:
- `switchLiveTab(tab, opts)` pushes unless `opts && (opts.silent || opts.history === false)`.
- `openLiveTranscription(id, opts)` pushes after a successful load/render when `!background && !opts.silent`.

In `service_admin.js`:
- `switchServiceTab(tab)` calls `pushViewHistory()` after `saveSessionState()`.

In `graph.js`:
- Any composite `switchTab('diary'); selectDiaryEntry(nodeId)` wraps in `_muteHistory` then `pushViewHistory()`; plain `switchTab('graph')` user actions rely on `switchTab`'s push.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_ia tests.test_dashboard_split`
Expected: PASS; also run `node --check` on every edited JS file.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js mem-mcp/templates/js/fact_pane.js mem-mcp/templates/js/diary.js mem-mcp/templates/js/clients.js mem-mcp/templates/js/live.js mem-mcp/templates/js/service_admin.js mem-mcp/templates/js/graph.js mem-mcp/tests/test_dashboard_history.py
git commit -m "push history for tab switches and content selections"
```

---

### Task 6: Restore all new hash destinations without writing history

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Test: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: extended `parseNavHash()`, 22-key state, `pushViewHistory()` muting, `loadClients()`, `selectClient()`, `selectContext()`, `switchLiveTab()`, `openLiveTranscription()`, `switchServiceTab()`, `clearDiaryView()`, `clearFactPane()`.
- Produces: `_navDestinationState(dest)` for every parse shape; async `restoreHistoryState(state)` with history muted and `_historyEntryHash` resynced; popstate/hashchange/boot deep links restore all destinations.

- [ ] **Step 1: Write the failing tests**

Add to `HistoryRestoreTest` in `test_dashboard_history.py`:

```python
def test_context_deep_link_restores_client_selection_after_load(self):
    out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
location.hash = '#context/ctx1';
location.href = 'http://localhost/gui#context/ctx1';
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_order = [];
switchTab = (t) => { activeTab = t; _order.push('tab:' + t); };
loadClients = async () => { _order.push('loadClients'); };
selectContext = (ctx, cli) => { _order.push('context:' + ctx); selectedContextId = ctx; selectedClientId = cli || 'c1'; };
selectClient = (id) => { _order.push('client:' + id); selectedClientId = id; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
seedHistoryState();
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.order = _order;
out.state = captureSessionState();
out.urls = __historyCalls.map(c => c[0] + ':' + c[2]);
""")
    self.assertEqual(out["order"], ["tab:clients", "loadClients", "context:ctx1"])
    self.assertEqual(out["state"]["activeTab"], "clients")
    self.assertEqual(out["state"]["selectedContextId"], "ctx1")
    self.assertEqual(out["state"]["selectedClientId"], "c1")
    self.assertEqual(out["urls"][-1], "replaceState:http://localhost/gui#context/ctx1")

def test_live_transcription_and_subtab_hashes_restore_muted(self):
    out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
loadLiveLanguages = async () => {};
loadLive = async () => {};
_calls = [];
switchTab = (t) => { activeTab = t; };
switchLiveTab = (tab, opts) => { _calls.push(['liveTab', tab, !!(opts && opts.silent)]); liveTab = tab; };
openLiveTranscription = async (id, opts) => { _calls.push(['open', id, !!(opts && opts.background)]); activeLiveTranscriptionId = id; };
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
location.hash = '#live/lt1/notes';
location.href = 'http://localhost/gui#live/lt1/notes';
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.calls = _calls;
out.state = captureSessionState();
out.historyCalls = __historyCalls;
""")
    self.assertEqual(out["state"]["activeTab"], "live")
    self.assertEqual(out["state"]["activeLiveTranscriptionId"], "lt1")
    self.assertEqual(out["state"]["liveTab"], "notes")
    self.assertIn(["liveTab", "notes", True], out["calls"])
    self.assertIn(["open", "lt1", True], out["calls"])
    self.assertEqual([c[0] for c in out["historyCalls"]], ["replaceState"])

def test_service_subtab_hash_restores_without_push(self):
    out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
_calls = [];
switchServiceTab = (tab) => { _calls.push(tab); serviceTab = tab; };
switchTab = (t) => { activeTab = t; if (t === 'service') switchServiceTab(serviceTab); };
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
location.hash = '#tab/service/backup';
location.href = 'http://localhost/gui#tab/service/backup';
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.calls = _calls;
out.state = captureSessionState();
out.historyCalls = __historyCalls;
""")
    self.assertEqual(out["calls"], ["backup"])
    self.assertEqual(out["state"]["activeTab"], "service")
    self.assertEqual(out["state"]["serviceTab"], "backup")
    self.assertEqual([c[0] for c in out["historyCalls"]], ["replaceState"])
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history.HistoryRestoreTest`
Expected: FAIL because `_navDestinationState` only handles fact/diary and restore does not restore clients/live/service.

- [ ] **Step 3: Implement extended destination state and restore**

In `core.js`:
- Extend `_navDestinationState(dest)` starting from `captureSessionState()`:
  - `fact` / `diary`: existing fields.
  - `client`: `activeTab='clients'`, `selectedClientId=id`, `selectedContextId=null`.
  - `context`: `activeTab='clients'`, `selectedContextId=id`; clear `selectedClientId` unless it is the owning client (restore resolves it after `loadClients()` when needed).
  - `live`: `activeTab='live'`, `activeLiveTranscriptionId=id`, `liveTab=dest.tab || 'transcription'`.
  - `tab`: `activeTab=dest.tab`; for `dest.sub` set `serviceTab`/`liveTab`; clear the corresponding selection when the hash is a bare tab destination (`#tab/memories` clears `selectedFactId`, `#tab/diary` clears `activeDiaryId`, `#tab/clients` clears both client/context, `#tab/live/<sub>` clears `activeLiveTranscriptionId`).
- Rework `restoreHistoryState(state)`:
  - Keep cancel pending jump, token bump, boot awaits, stale-token checks, and returning `token`.
  - Wrap the apply + restore operations in `_historySuppress++` / `try ... finally { _historySuppress--; }` (including awaited loads) so nothing pushes.
  - Apply snapshot; `switchTab(tab)` under suppression; repaint filter controls as today.
  - Memories: `renderMemories()`; select `selectedFactId` with `{history:false}` or `clearFactPane()`.
  - Diary: `selectDiaryEntry(activeDiaryId, {history:false})` or `clearDiaryView()`.
  - Clients: `await loadClients()` (guard `typeof`), re-check token, then if `snapshot.selectedContextId` call `selectContext(snapshot.selectedContextId, snapshot.selectedClientId || null)` (muted), else if `snapshot.selectedClientId` call `selectClient(snapshot.selectedClientId)`, else remove `.detail-open`; guard element lookups for the fake DOM.
  - Live: `switchLiveTab(snapshot.liveTab || 'transcription', {silent:true})`; if `snapshot.activeLiveTranscriptionId` `await openLiveTranscription(snapshot.activeLiveTranscriptionId, {background:true})` (guard token after await).
  - Service: `switchServiceTab(snapshot.serviceTab || 'users')` is already invoked by `switchTab('service')`; under suppression it will not push.
  - At the end set `_historyEntryHash = _canonicalViewHash(captureSessionState())`.
- In `_replaceResolvedHistoryState(expectedToken)`, also keep `_historyEntryHash` in sync after the `replaceState` (set it from `captureSessionState()`).
- Keep `initRecordHistory()` popstate/hashchange/boot structure; hashchange and boot now work for every parse shape via `_navDestinationState`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_ia tests.test_dashboard_split`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js mem-mcp/tests/test_dashboard_history.py
git commit -m "restore tab and selection history destinations"
```

---

### Task 7: Documentation and final verification

**Files:**
- Modify: `docs/features.md`
- Modify: `docs/focused-tests.md`
- Modify: `AGENTS.md`
- Modify: `README.md`
- Modify: `task_history.md`

**Interfaces:**
- Consumes: shipped behavior from Tasks 1–6; spec `docs/superpowers/specs/2026-12-25-gui-layout-sidebars-brief-split-design.md`.
- Produces: docs matching the new sidebar/collapse behavior, client scope fill/brief split, and broader browser-history coverage.

- [ ] **Step 1: Update the feature docs**

In `docs/features.md`:
- Extend "Record Link Navigation History" (rename or add a lead paragraph "Browser History Navigation") to state that main tab switches, fact/diary selections (including repeated selections), client/project selections, live transcription selections, and live/Service sub-tabs each push a namespaced hash (`#record/...`, `#client/...`, `#context/...`, `#live/...`, `#tab/...`) with a 22-key snapshot; restores are muted and composite actions push once.
- "Client Panel Navigation" / "Diary Screen Layout" / "Dashboard Shell & Theme": document the merged memories filter sidebar (collapse hides filters only), the single diary sidebar holding calendar + entries (collapse hides calendar only), and the client scope panel filling available height with the stacked 50/50 `has-brief` split and CSS-class status/body sizing, plus mobile overrides.
- "Meeting-Prep Brief": note the `has-brief` split and that brief markup lives in `.scope-brief-block` with the tabs/panes in `.scope-tabs-panes`.

In `docs/focused-tests.md`: update the dashboard suites account to mention the extended history coverage (tabs/selections/restore) and the new sidebar/fill layout pins.

In `AGENTS.md`: update the dashboard paragraph to mention tab/selection history navigation; keep the focused-test command unchanged (no new suite).

In `README.md`: update the "Record Link Navigation History" bullet to include main tab switches and content selections, and mention sidebar/brief layout behavior if the feature list covers it.

In `task_history.md`: add a newest-first entry with what shipped, commits from Tasks 1–6, verification commands/results, and the gotcha that collapse selectors must never target `#memories-list` / `#diary-dates-list` and that history pushes must be muted during restore/boot.

- [ ] **Step 2: Run the verification suite**

Run from `mem-mcp`:

```bash
python3 -m unittest -v tests.test_mobile_layout tests.test_dashboard_ia tests.test_dashboard_split tests.test_dashboard_theme tests.test_dashboard_history tests.test_briefing tests.test_roster tests.test_docs_trees
```
Expected: all pass.

Run:
```bash
node --check templates/js/core.js
node --check templates/js/fact_pane.js
node --check templates/js/diary.js
node --check templates/js/clients.js
node --check templates/js/briefing_actions.js
node --check templates/js/live.js
node --check templates/js/service_admin.js
node --check templates/js/graph.js
git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check
```
Expected: clean. Also run the full AGENTS.md focused suite; record any pre-existing failures by name instead of claiming the full suite green.

- [ ] **Step 3: Commit**

```bash
git add docs/features.md docs/focused-tests.md AGENTS.md README.md task_history.md
git commit -m "document sidebar layout, brief split, and tab/selection history"
```
