# Browser Back/Forward for Internal Record Links (Short Design)

**Date:** 2026-12-25  
**Status:** Approved (user picked namespaced hash + `pushState`/`popstate` with per-entry snapshots and delegated `data-nav` clicks)

## Intent

Following a linked fact from a diary entry or another fact is navigation inside the
dashboard, but the SPA never adds browser history entries. Pressing Back therefore
leaves `/gui` and lands on the landing page. Back/Forward should step through the
chain of followed record links instead, restoring the view you left each time.

## Goals

- Following a record link adds one browser history entry; Back and Forward move
  through those entries inside the dashboard.
- Restoring an entry brings back the view as it was: tab, selected fact/diary
  entry, search text, category and letter filters, diary filters, and scope
  filters. In particular, undoing a `jumpToMemory` restores the filters it cleared.
- The first Back after the first followed link stays inside the dashboard
  (the initial `/gui` entry is seeded with the state at entry), and only a
  further Back reaches the landing page.
- A deep link (`/gui#record/fact/<id>` or `/gui#record/diary/<id>`) opened in a
  fresh tab or after reload resolves to that record.

## Non-goals / anti-goals

- No server route, nginx or API changes — `/gui` stays the only dashboard HTML route.
- No history entries for menu items, "Extract names", link edit/delete, scope
  chips, editors, tab buttons, list-row selections, graph clicks, briefing rows,
  or live-note references. Only the three record-to-record link badges push.
- No change to `saveSessionState`/`loadSessionState` or the `mem_vault_session_state`
  localStorage contract; on load with a `#record/...` hash, the URL wins over
  the stored selection.

## Constraints

- Dashboard assets are absolute `{{BASE_URL}}/gui/...`, so a hash works under
  the `/mem-mcp` nginx mount without a server catch-all.
- Setup already uses `#setup-connect` / `#setup-access` / `#setup-skills`
  anchors (`partials/page-setup.html:4-6`); `#record/...` is a separate namespace
  and non-matching hashes are ignored.
- Classic ordered scripts, `core.js` first, no ES modules. `core.js` loads
  session state at parse time and `init()` kicks off `loadMemories()` and
  `loadDiary()` without awaiting; restoration must wait for those loads and
  apply state *after* them, because `loadDiary()` selects a default entry.
- `tests.test_dashboard_split` pins script load order, `DASHBOARD_ASSETS`,
  inline handler declarations and queried ids. `tests.test_dashboard_theme`
  establishes the pattern of executing extracted dashboard JS under a fake DOM in
  Node, which this feature's tests should follow.

## Approaches considered

- **A (picked):** Namespaced hash (`#record/fact/<id>`, `#record/diary/<id>`),
  `history.pushState` with a per-entry view snapshot, `popstate` restores the
  snapshot, and one delegated click handler on `.link-content[data-nav-*]`.
  No server changes, exact view restoration including cleared filters, and an
  explicit markup boundary between navigation and actions.
- **B (rejected):** Encode the whole view state in the hash. Stateless and
  copy-pasteable, but long brittle URLs and serialization/validation of every
  filter for little benefit here.
- **C (rejected):** History API path URLs (`/gui/fact/<id>`). Cleaner URLs,
  but requires a new `/gui/{path}` catch-all route and auth-guard/nginx care.
- **D (rejected):** `hashchange` plus a separate JS stack. Loses the stack on
  reload while the URL still names a record.

## Approved design

### One state shape

Factor `captureSessionState()` out of `saveSessionState()` in `core.js` so localStorage
persistence and history snapshots share the exact same fields (tab, selected
fact/diary, searches, categories, letter/diary filters, client/context filters,
service/live sub-tabs, build-mode state). Add `applySessionState(state)` that
assigns those globals and restores the corresponding input values
(`#search-query`, `#sort-order`, `#diary-search-input`). `loadSessionState()`
keeps its localStorage validation and calls `applySessionState`.

### Navigation links

Add `data-nav-kind="fact|diary"` and `data-nav-id="<id>"` to the three
`.link-content` spans and remove their inline `onclick`:

- fact → fact and fact → diary in `renderLinkSection` (`fact_pane.js:590`, `598`)
- diary → fact mentions in `renderDiaryViewMode` (`diary.js:500`; keep the
  edit-mode mention badge at `diary.js:789` action-only, with no `data-nav`)

A single document click listener in `core.js` (registered in `init()`) matches
`.link-content[data-nav-kind]`, awaits the boot `loadMemories()` / `loadDiary()`
promises, performs the existing navigation (`jumpToMemory(id)` for a fact target,
`switchTab('diary'); selectDiaryEntry(id)` for a diary target), and then calls
`history.pushState(captureSessionState(), '', '#record/' + kind + '/' + encodeURIComponent(id))`.
Capturing *after* the existing navigation means the snapshot matches the actual
resulting view, including any filters `jumpToMemory` cleared. Edit/delete
buttons are siblings of `.link-content` and are never matched.

### Seed, popstate and deep links

- **Seed on boot:** `init()` calls `history.replaceState(captureSessionState(), '', location.href)`
  before any navigation, so the initial `/gui` entry has a state object. If
  `location.hash` matches `#record/<kind>/<id>`, apply that destination after
  the data loads and `replaceState` the resulting state on the same entry.
  Non-matching hashes (`#setup-connect`, etc.) are left untouched.
- **Back/Forward:** `window.addEventListener('popstate', ...)` restores
  `event.state` via `applySessionState`, awaits data readiness, then calls
  `switchTab(state.activeTab)` followed by `selectFact(state.selectedFactId)` or
  `selectDiaryEntry(state.activeDiaryId)` for the active tab, re-rendering the
  lists as needed. A monotonically increasing restore token prevents rapid
  Back clicks from interleaving asynchronous restores. Restoring never pushes.
- **Manual hash edits:** a `hashchange` listener ignores non-`#record/...`
  hashes and applies a matching hash as a navigation without pushing a new
  entry (`pushState` does not fire `hashchange`, so the two do not double-fire).

### Tests, guards and docs

- Add a focused dependency-light suite `tests/test_dashboard_history.py` that
  extracts the history helpers from `core.js` and executes them under a fake
  `history`/`location`/`document`/`window` in Node (following
  `test_dashboard_theme.py`), pinning: push on link badge clicks only, no push
  for action controls, seed entry on boot, Back/Forward state restoration
  including filters, `#setup-*` hashes ignored, and deep-link resolution on load.
- `tests.test_dashboard_split` continues to pass unchanged (no new asset files;
  no dangling inline handlers or queried ids).
- Document the history contract under a new "Record Link Navigation History"
  subsection in `docs/features.md` (near Dashboard Shell & Theme) and add the
  new suite to `docs/focused-tests.md` and `AGENTS.md`'s focused-test command.

## Implementation notes (builder discretion)

- Keep all history logic in `core.js` so there is one push point and one restore
  point; the two renderers only gain `data-nav-*` attributes.
- Store the boot `loadMemories()` / `loadDiary()` promises in `core.js` so the
  click and restore paths await in-flight loads without re-fetching.
- Guard against `history.pushState` throwing (e.g. sandboxed contexts) so a
  history failure never breaks record navigation itself.
