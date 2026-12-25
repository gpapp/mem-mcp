# Browser Back/Forward for Internal Record Links Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Back/Forward step through followed record links in the dashboard instead of leaving `/gui` for the landing page, without adding history entries for action controls.

**Architecture:** Namespaced hash URLs (`#record/fact/<id>`, `#record/diary/<id>`) with `history.pushState` carrying a per-entry snapshot of the view state. One delegated click listener on `.link-content[data-nav-*]` in `core.js` is the single push point; `popstate`/`hashchange`/boot deep-link resolution share one restore path. No server, nginx or API changes.

**Tech Stack:** Vanilla ordered classic JS under `mem-mcp/templates/js/` (`core.js` first), Jinja-rendered templates, Python `unittest` with a Node fake-DOM harness (the pattern in `tests/test_dashboard_theme.py`).

**Spec:** `docs/superpowers/specs/2026-12-25-browser-history-navigation-design.md`

## Global Constraints

- `/gui` is the only dashboard HTML route; dashboard assets are absolute `{{BASE_URL}}/gui/...` and `DASHBOARD_ASSETS` in `gui.py` must stay equal to the scripts loaded in `dashboard.html`.
- Classic ordered scripts, no ES modules; every JS file keeps its 3-line header contract and loads exactly once.
- Inline handlers must name a declared function; every queried id must exist in expanded markup, be created by a script, or be a documented runtime injector (`tests.test_dashboard_split`).
- Setup anchors `#setup-connect`, `#setup-access`, `#setup-skills` (`partials/page-setup.html:4-6`) must not be interpreted as record navigation.
- `saveSessionState` / `loadSessionState` and `localStorage['mem_vault_session_state']` keep their existing contract; on load with a `#record/...` hash the URL wins over the stored selection.
- Only the three record-link badges push history: `fact_pane.js:590`, `fact_pane.js:598`, `diary.js:500`. All other controls (menus, "Extract names", link edit/delete, scope chips, editors, tab buttons, list rows, graph clicks, briefing rows, live refs, `diary.js:789` edit-mode badge) never push.
- History API calls may throw in sandboxed contexts; a history failure must never break record navigation.
- Test suites are dependency-light and run from `mem-mcp/`; no Neo4j, Qdrant, Ollama or browser is required. Run `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` after edits.

## Review Focus

These are the failure modes the spec implies that the core tests below do not exercise by themselves; each is pinned by the named test in its owning task.

- A deep link to a deleted or unknown record id must stay in the dashboard with a "not found" view instead of throwing or leaving a stale pane → `test_a_deep_link_to_an_unknown_record_stays_in_the_dashboard` (Task 3).
- Rapid Back/Forward while boot `loadMemories()`/`loadDiary()` are still in flight must not apply an older restore after a newer one → `test_rapid_restores_ignore_stale_generations` (Task 3).
- `#setup-connect` and other non-record hashes must not push or restore history → `test_setup_anchor_hashes_are_ignored` (Task 2).
- `history.pushState`/`replaceState` throwing (sandboxed context) must not interrupt navigation → `test_history_api_failure_does_not_break_navigation` (Task 2).
- Reload or fresh tab on `#record/...` must open the hash record even when `localStorage` remembers a different selection → `test_deep_link_wins_over_localstorage_on_load` (Task 3).

---

### Task 1: One shared session-state shape in `core.js`

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Create: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: existing globals in `core.js` (`activeTab`, `serviceTab`, `lastSearchQuery`, `lastSortOrder`, `activeCategory`, `activeGraphCategories`, `activeLetterFilter`, `clientFilter`, `contextFilter`, `selectedFactId`, `diarySearchQuery`, `diaryMonthYear`, `selectedDiaryDate`, `selectedMonth`, `activeDiaryId`, `activeLiveTranscriptionId`, `liveTab`, `isBuildMode`, `buildGraphNodes`), `localStorage['mem_vault_session_state']`, `SERVICE_TABS`, `LIVE_TABS`.
- Produces:
  - `captureSessionState() -> object`: returns a plain copy of every field currently written by `saveSessionState()` (same keys, `activeGraphCategories` and `buildGraphNodes` as arrays).
  - `applySessionState(state) -> None`: assigns the validated globals and restores `#search-query`, `#sort-order`, `#diary-search-input` values when those elements exist; no DOM or `switchTab` side effects beyond those assignments.
  - `saveSessionState()` writes `JSON.stringify(captureSessionState())` to `localStorage['mem_vault_session_state']` inside its existing try/catch.
  - `loadSessionState()` keeps its existing validation (`activeTab`, `SERVICE_TABS`, `LIVE_TABS`, `hideInactiveClients` back-compat) and delegates assignment to `applySessionState`.

- [ ] **Step 1: Write the failing test**

Create `mem-mcp/tests/test_dashboard_history.py` with a Node fake-DOM harness following `tests/test_dashboard_theme.py` (`_NODE_HARNESS` style: stub `document.getElementById` with a generic fake element carrying `classList`, `style`, `value`, `textContent`, `addEventListener`, `querySelectorAll`; stub `window`, `localStorage`, `fetch` as in the theme harness; append the contents of `templates/js/core.js`; emit `JSON.stringify(out)` from `__CASES__`). Add:

```python
class HistoryStateTest(unittest.TestCase):
    def test_capture_and_save_share_one_state_shape(self):
        # assert captureSessionState() has exactly the 18 keys of the existing
        # saveSessionState payload, activeGraphCategories/buildGraphNodes are
        # arrays, and saveSessionState() writes JSON.stringify(captureSessionState())
        # to localStorage['mem_vault_session_state']
        ...

    def test_apply_session_state_restores_globals_and_inputs(self):
        # set captureSessionState() fields to distinct non-default values,
        # applySessionState(snapshot), assert every global and the three input
        # values (#search-query, #sort-order, #diary-search-input) match
        ...

    def test_load_session_state_keeps_validation(self):
        # store a state with serviceTab 'gone', liveTab 'gone', activeTab 'memories',
        # call loadSessionState(), assert serviceTab/liveTab stay at defaults
        # and other fields load from storage
        ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history`
Expected: FAIL (`captureSessionState is not defined` under Node).

- [ ] **Step 3: Implement `captureSessionState()` and `applySessionState(state)` in `mem-mcp/templates/js/core.js`**

Replace the body of `saveSessionState()` with `localStorage.setItem('mem_vault_session_state', JSON.stringify(captureSessionState()))` and the body of `loadSessionState()` with a call to `applySessionState(parsed)` after the existing `serviceTab`/`liveTab` validation; keep the top-level `loadSessionState();` call at line 429 and the try/catch guards intact.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_split tests.test_dashboard_theme`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js mem-mcp/tests/test_dashboard_history.py
git commit -m "share one session state shape between localStorage and history"
```

### Task 2: Navigation link badges, seed and push path

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Modify: `mem-mcp/templates/js/fact_pane.js`
- Modify: `mem-mcp/templates/js/diary.js`
- Test: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: `captureSessionState()` (Task 1), `jumpToMemory(id)` (`fact_pane.js:1189`), `selectDiaryEntry(id)` (`diary.js:432`), `switchTab(tab)` (`core.js:1110`), `_bootMemories` / `_bootDiary` (boot promises set in `init()`).
- Produces:
  - `parseNavHash(hash) -> {kind: 'fact'|'diary', id: str} | None`: matches `^#record/(fact|diary)/([^/]+)$` only, with `decodeURIComponent` on the id.
  - `recordHash(kind, id) -> str`: returns `'#record/' + kind + '/' + encodeURIComponent(id)`.
  - `seedHistoryState() -> None`: `history.replaceState(captureSessionState(), '', location.href)` in try/catch; called at the start of `init()`.
  - `handleNavClick(event) -> None`: delegated document click handler; matches `event.target.closest('.link-content[data-nav-kind][data-nav-id]')`, awaits `_bootMemories` and `_bootDiary`, runs `jumpToMemory(id)` for `kind === 'fact'` or `switchTab('diary'); selectDiaryEntry(id)` for `kind === 'diary'`, then `history.pushState(captureSessionState(), '', recordHash(kind, id))` in try/catch.
  - `init()` additionally stores `_bootMemories = loadMemories(); _bootDiary = loadDiary();` (replacing the two bare calls) and calls `seedHistoryState()` and `document.addEventListener('click', handleNavClick)`.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_dashboard_history.py`)

```python
class HistoryPushTest(unittest.TestCase):
    def test_parse_nav_hash_accepts_only_record_hashes(self):
        # '#record/fact/abc' -> {'kind':'fact','id':'abc'};
        # '#record/diary/d1' -> {'kind':'diary','id':'d1'};
        # '#setup-connect', '', '#record/other/x', '#' -> None
        ...

    def test_seed_replaces_initial_entry_without_changing_url(self):
        # call seedHistoryState(); assert history.replaceState called once with
        # captureSessionState() and location.href
        ...

    def test_link_badge_click_pushes_fact_and_diary_entries(self):
        # fake target.closest returns {dataset:{navKind:'fact', navId:'f2'}};
        # await handleNavClick(event); assert jumpToMemory('f2') called,
        # history.pushState called with '#record/fact/f2' and a snapshot whose
        # selectedFactId === 'f2'; repeat with navKind 'diary', navId 'd2'
        # and assert switchTab('diary') + selectDiaryEntry('d2') + '#record/diary/d2'
        ...

    def test_setup_anchor_hashes_are_ignored(self):
        # parseNavHash('#setup-connect') is None; a click whose closest()
        # returns null calls neither jumpToMemory/selectDiaryEntry nor pushState
        ...

    def test_history_api_failure_does_not_break_navigation(self):
        # make history.pushState and history.replaceState throw;
        # seedHistoryState() and handleNavClick() do not throw and
        # jumpToMemory('f2') still ran
        ...

    def test_link_badges_are_the_only_data_nav_elements(self):
        # source pins via source_lookup: renderLinkSection's two .link-content
        # spans and renderDiaryViewMode's mention badge carry data-nav-kind and
        # data-nav-id and have no inline onclick; diary.js's edit-mode badge
        # (line 789) has no data-nav-kind; menu/extract/action handlers are
        # unchanged
        ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history`
Expected: FAIL (new functions/markup missing).

- [ ] **Step 3: Implement the push path**

In `mem-mcp/templates/js/core.js`, add `parseNavHash`, `recordHash`, `seedHistoryState`, `handleNavClick` and a boot promise pair (`let _bootMemories = null; let _bootDiary = null;`), update `init()` as described in Interfaces.

In `mem-mcp/templates/js/fact_pane.js`, replace the inline `onclick` on the two `.link-content` spans in `renderLinkSection` (`lines 590 and 598`) with `data-nav-kind="diary" data-nav-id="${l.target_id}"` and `data-nav-kind="fact" data-nav-id="${l.target_id}"` respectively, keeping `style="cursor:pointer;"` and `class="link-content"`.

In `mem-mcp/templates/js/diary.js`, replace the inline `onclick="jumpToMemory('${m.id}')"` on the mention badge in `renderDiaryViewMode` (`line 500`) with `data-nav-kind="fact" data-nav-id="${m.id}"`; leave the edit-mode badge at line 789 unchanged.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_split tests.test_dashboard_theme tests.test_dashboard_ia`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js mem-mcp/templates/js/fact_pane.js mem-mcp/templates/js/diary.js mem-mcp/tests/test_dashboard_history.py
git commit -m "push history entries for followed record links"
```

### Task 3: popstate restore, deep links and docs

**Files:**
- Modify: `mem-mcp/templates/js/core.js`
- Modify: `docs/features.md`, `docs/focused-tests.md`, `AGENTS.md`
- Test: `mem-mcp/tests/test_dashboard_history.py`

**Interfaces:**
- Consumes: `parseNavHash`, `recordHash`, `captureSessionState`, `applySessionState`, `_bootMemories`, `_bootDiary`, `switchTab`, `renderMemories`, `selectFact`, `clearFactPane`, `selectDiaryEntry`.
- Produces:
  - `restoreHistoryState(state) -> Promise<void>`: increments module-level `_historyRestoreToken`, awaits `_bootMemories` and `_bootDiary`, exits if the token is stale, calls `applySessionState(state || captureSessionState())`, calls `switchTab(snapshot.activeTab || 'memories')`, then for `'memories'` calls `renderMemories()` and `selectFact(snapshot.selectedFactId)` (or `clearFactPane()` when null), and for `'diary'` calls `selectDiaryEntry(snapshot.activeDiaryId)` when set. Must never call `pushState` or `replaceState`.
  - `initRecordHistory() -> None`: called from `init()` right after `seedHistoryState()`; registers `window.addEventListener('popstate', e => restoreHistoryState(e.state))` and `window.addEventListener('hashchange', ...)` (hashchange ignores non-`#record/...` hashes and restores a destination state without pushing; `pushState` does not fire `hashchange`); if `parseNavHash(location.hash)` matches on boot, calls `restoreHistoryState(destinationState).then(() => history.replaceState(captureSessionState(), '', location.href))` in try/catch so the deep-linked entry's state matches the resolved view.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_dashboard_history.py`)

```python
class HistoryRestoreTest(unittest.TestCase):
    def test_popstate_restores_tab_selection_and_cleared_filters(self):
        # capture a snapshot with activeTab 'memories', selectedFactId 'f1',
        # lastSearchQuery 'alpha', activeCategory 'Decision', then a navigation
        # snapshot with filters cleared and selectedFactId 'f2';
        # dispatch popstate with the first snapshot and await the restore;
        # assert globals, input values, switchTab('memories'), renderMemories(),
        # selectFact('f1'), and no pushState/replaceState calls
        ...

    def test_forward_restores_diary_entry(self):
        # dispatch popstate with a snapshot whose activeTab is 'diary' and
        # activeDiaryId 'd1'; assert switchTab('diary') and selectDiaryEntry('d1')
        ...

    def test_deep_link_wins_over_localstorage_on_load(self):
        # localStorage state selects 'f1', location.hash = '#record/diary/d2';
        # call init() (or seedHistoryState() + initRecordHistory()) and await
        # the deep-link restore; assert switchTab('diary') and
        # selectDiaryEntry('d2'), and replaceState called with the resolved state
        ...

    def test_a_deep_link_to_an_unknown_record_stays_in_the_dashboard(self):
        # location.hash = '#record/fact/deleted-id' with memories = [];
        # restore resolves without throwing, calls clearFactPane() or
        # selectFact('deleted-id') (which clears the pane), never navigates away
        ...

    def test_rapid_restores_ignore_stale_generations(self):
        # use deferred boot promises; dispatch popstate with snapshot A then
        # snapshot B; resolve boot; assert only B's tab/selection were applied
        ...

    def test_hashchange_ignores_setup_anchors(self):
        # location.hash = '#setup-connect'; dispatch hashchange; assert no
        # restore/push/replace happened
        ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history`
Expected: FAIL (`restoreHistoryState` / `initRecordHistory` not defined).

- [ ] **Step 3: Implement restore and update docs**

Add `restoreHistoryState` and `initRecordHistory` in `core.js` and wire `initRecordHistory()` into `init()` immediately after `seedHistoryState()`.

In `docs/features.md`, add a "Record Link Navigation History" subsection after "Dashboard Shell & Theme" stating: link badges carry `data-nav-*` and push `#record/<kind>/<id>` with a per-entry state snapshot; `popstate` restores tab, selection and filters; the initial `/gui` entry is seeded and deep links resolve on load; `#setup-*` anchors and action controls never push; no server routes are involved.

In `docs/focused-tests.md`, extend the dashboard suites paragraph to describe `test_dashboard_history` (source pins for `data-nav-*` plus Node fake-DOM execution of capture/apply/push/restore). In `AGENTS.md`, add `tests.test_dashboard_history` to the focused-test command beside the other dashboard suites.

- [ ] **Step 4: Run full verification**

Run:
```bash
cd mem-mcp && python3 -m unittest -v tests.test_dashboard_history tests.test_dashboard_split tests.test_dashboard_theme tests.test_dashboard_ia tests.test_mobile_layout
git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check
```
Expected: PASS with clean diff check.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/templates/js/core.js docs/features.md docs/focused-tests.md AGENTS.md mem-mcp/tests/test_dashboard_history.py
git commit -m "restore dashboard views on browser Back/Forward"
```
