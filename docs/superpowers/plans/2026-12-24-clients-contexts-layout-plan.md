# Clients / Projects Screen Layout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rework the Clients screen into a client→project sidebar tree with a tabbed content pane and actions consolidated in the detail hamburger menu.

**Architecture:** Keep the existing master-detail shell (`clients-layout` / sidebar / main / `detail-open`) and reuse existing data/load functions. Extend `clients.js` so the sidebar renders expandable client rows with nested project rows; selection state tracks either a client or a project. The detail pane renders a header + hamburger menu + tabs (Items/Sharing/Corrections for client, Items/Sharing for project), reusing `toggleScopeItems`, sharing renderers, and corrections renderers.

**Tech Stack:** Vanilla JS, HTML templates (Jinja-rendered), CSS in `mem-mcp/templates/dashboard.css`, Python unittest source-contract tests.

**Spec:** `docs/superpowers/specs/2026-12-24-clients-contexts-layout-design.md`

## Global Constraints

- Keep existing master-detail contract: `#page-clients .clients-layout`, `#client-list`, `#client-detail`, `#client-back`, `detail-open` mobile toggle.
- Keep existing action functions reachable: `createClient`, `createProjectFor`, `renameClient`, `renameContext`, `toggleClient`, `toggleContext`, `toggleCrossClient`, `deleteClient`, `deleteContext`, and calls to `openShareDialog` / `openClientCorrections`.
- Shared/read-only clients and projects expose no write actions.
- No API/route/data-model changes; no new Projects page.

## Review Focus

- Selecting a project after selecting a client (and vice versa) must not leave stale detail/tab state (wrong id passed to items/sharing/corrections loaders).
- Shared clients/projects must not show write actions in the hamburger menu or tab content.
- Mobile `detail-open` behavior must still show only detail when a row is selected and return on Back.
- The Items tab must actually load (not an empty panel) for both client and project selections.
- `createProjectFor` must still work after the inline form is removed (menu action needs a name source).

---

### Task 1: Lock the new structure with source-contract tests

**Files:**
- Modify: `mem-mcp/tests/test_dashboard_ia.py`

**Interfaces:**
- Consumes: existing test helpers `_js_function`, `_CLIENTS_JS`, `_CLIENTS_PAGE`.
- Produces: updated/added tests that define the new tabbed/tree contract.

- [ ] **Step 1: Update `ClientsMasterDetailTests.test_the_detail_renders_the_four_sections` to assert tabbed content**

Replace the body of `test_the_detail_renders_the_four_sections` with:

```python
    def test_the_detail_renders_the_tabbed_content(self):
        body = _js_function(_CLIENTS_JS, "_renderClientCard")
        for marker in ('class="client-tabs"', 'data-tab="items"', 'data-tab="sharing"', 'data-tab="corrections"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, body)
        self.assertIn("function renderClientDetail(", _CLIENTS_JS)
```

- [ ] **Step 2: Add a test that project rows render and selection exists**

Add to `ClientsMasterDetailTests`:

```python
    def test_sidebar_renders_project_rows_and_selects_them(self):
        row = _js_function(_CLIENTS_JS, "_renderClientRow")
        self.assertIn("client-tree-project", row)
        self.assertIn("selectContext(", row)
        self.assertIn("function selectContext(", _CLIENTS_JS)
        self.assertIn("renderClientDetail(", _js_function(_CLIENTS_JS, "selectContext"))
```

- [ ] **Step 3: Add a test that project detail has Items and Sharing tabs but no Corrections**

Add to `ClientsMasterDetailTests`:

```python
    def test_project_detail_renders_items_and_sharing_tabs(self):
        body = _js_function(_CLIENTS_JS, "_renderContextCard")
        for marker in ('data-tab="items"', 'data-tab="sharing"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, body)
        self.assertNotIn('data-tab="corrections"', body)
```

- [ ] **Step 4: Run the updated tests to see them fail for the right reason**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_ia.ClientsMasterDetailTests`
Expected: FAIL — `_renderClientCard` has no tabs yet, and `_renderContextCard`/`selectContext` do not exist. Existing tests in the class should still pass.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/tests/test_dashboard_ia.py
git commit -m "test: define tabbed clients/projects layout contract"
```

### Task 2: Build the sidebar client→project tree

**Files:**
- Modify: `mem-mcp/templates/js/clients.js`
- Modify: `mem-mcp/templates/dashboard.css`

**Interfaces:**
- Consumes: `clientListCache`, existing `selectClient`, `loadClients`.
- Produces: `_renderClientRow(c)` renders nested project rows with `selectContext(ctxId, clientId)`; `selectedClientId`/`selectedContextId` state.

- [ ] **Step 1: Add selection state and context lookup**

In `clients.js`, near `let selectedClientId = null;`, add:

```js
  let selectedContextId = null;

  function _contextById(id) {
    for (const c of (clientListCache || [])) {
      for (const x of (c.contexts || [])) {
        if (x.id === id) return { client: c, context: x };
      }
    }
    return null;
  }
```

- [ ] **Step 2: Render project sub-rows inside `_renderClientRow`**

Add project rows under each client row. Each project row:

```js
<div class="client-tree-project${selectedContextId === x.id ? ' selected' : ''}"
     data-context-id="${x.id}" data-client-id="${c.id}"
     onclick="selectContext('${x.id}', '${c.id}')">
  <span class="client-dot ${xon ? 'on' : 'off'}" aria-hidden="true"></span>
  <span class="client-row-name">${escHtml(x.name)}</span>
</div>
```

Keep the existing client row menu button and menu contract intact (tests require it).

- [ ] **Step 3: Add `selectContext`**

```js
  function selectContext(contextId, clientId) {
    const found = _contextById(contextId);
    if (!found) return;
    selectedClientId = clientId || (found.client && found.client.id) || null;
    selectedContextId = contextId;
    document.querySelectorAll('#client-list .client-row').forEach(r => {
      r.classList.toggle('selected', r.dataset.clientId === selectedClientId && !selectedContextId);
    });
    document.querySelectorAll('#client-list .client-tree-project').forEach(r => {
      r.classList.toggle('selected', r.dataset.contextId === contextId);
    });
    renderClientDetail(found.client ? found.client.name : selectedClientId);
    const layout = document.querySelector('.clients-layout');
    if (layout) layout.classList.add('detail-open');
  }
```

Also update `selectClient` to clear `selectedContextId = null;` and clear project selected classes.

- [ ] **Step 4: Style the tree rows**

Add to `dashboard.css` near the existing `.client-row` rules:

```css
    .client-tree-project { display: flex; align-items: center; gap: .45rem;
      padding: .35rem .5rem .35rem 1.4rem; border: 1px solid transparent;
      border-radius: var(--radius-sm); cursor: pointer; font-size: .82rem; }
    .client-tree-project:hover { background: var(--surface-2); }
    .client-tree-project.selected { background: var(--primary-soft); border-color: var(--primary); }
    .client-tree-project .client-dot { width: .45rem; height: .45rem; }
```

- [ ] **Step 5: Run tests**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_ia.ClientsMasterDetailTests`
Expected: tree/selection tests pass; tab tests still fail until Task 3.

- [ ] **Step 6: Commit**

```bash
git add mem-mcp/templates/js/clients.js mem-mcp/templates/dashboard.css
git commit -m "feat(clients): render client-project tree in sidebar"
```

### Task 3: Make the detail pane tabbed for clients

**Files:**
- Modify: `mem-mcp/templates/js/clients.js`
- Modify: `mem-mcp/templates/dashboard.css`

**Interfaces:**
- Consumes: existing `_renderSharingSection`, `_renderCorrectionsSection`, `loadClientSharing`, `loadInlineCorrections`, `toggleScopeItems`.
- Produces: `_renderClientCard(c)` renders header + hamburger menu + tabs (`items`, `sharing`, `corrections`); `renderClientDetail` loads the active tab content.

- [ ] **Step 1: Add a small tab helper**

In `clients.js` add:

```js
  function _switchClientTab(tab, rootId) {
    const root = document.getElementById(rootId || 'client-detail');
    if (!root) return;
    root.querySelectorAll('[data-client-tab-btn]').forEach(b => b.classList.toggle('active', b.dataset.clientTabBtn === tab));
    root.querySelectorAll('[data-client-tab-panel]').forEach(p => { p.hidden = p.dataset.clientTabPanel !== tab; });
  }
```

- [ ] **Step 2: Rework `_renderClientCard(c)` into header + tabs**

Render:
- header: dot, name, chips, hamburger menu button (`detail-client-menu`) using existing `_clientMenuItems(c)`.
- tabs bar with buttons: `Items`, `Sharing`, `Corrections` (`data-client-tab-btn` / onclick `_switchClientTab(...)`).
- panels (`data-client-tab-panel`): 
  - `items`: contains `<div class="scope-items-panel open" id="scope-items-cli-${c.id}"></div>`
  - `sharing`: contains existing `_renderSharingSection(c)`
  - `corrections`: contains existing `_renderCorrectionsSection(c)`

Remove the old inline Projects section, Sharing section heading block, Corrections section heading block, and Danger zone section from the card. Keep actions in the menu. Add "Add project" to client menu (calls a prompt-based helper).

- [ ] **Step 3: Add prompt-based `createProjectForClient` and adjust `createProjectFor`**

Make `createProjectFor` work without the old inline input:

```js
  async function createProjectFor(clientId) {
    const inp = document.getElementById('new-project-name-' + clientId);
    let name = inp ? inp.value : '';
    if (!name) name = prompt('New project name:') || '';
    name = name.trim();
    if (!clientId) { toast('Select a client first'); return; }
    if (!name) { return; }
    try {
      await api.post('contexts', {name, clientId});
      toast('✅ Project created');
      if (inp) inp.value = '';
      await loadClients();
    } catch(e) { toastApiError(e, e && e.status === 409 ? 'Project name already exists for this client' : 'Could not create project'); }
  }
```

- [ ] **Step 4: Load tab content after paint**

In `renderClientDetail`, when rendering a client, after paint:
- `if (SHARING_ENABLED) loadClientSharing(c);`
- `if (!c.shared) loadInlineCorrections();`
- auto-load items: call `toggleScopeItems('cli-' + c.id, 'client', c.id)` only when the panel exists and is not already loaded (`!panel.dataset.loaded`).

Guard so a selected project renders project detail instead (Task 4).

- [ ] **Step 5: Add tab CSS**

```css
    .client-tabs { display: flex; gap: .25rem; border-bottom: 1px solid var(--border); margin-bottom: .75rem; }
    .client-tab-btn { padding: .55rem .8rem; border: none; border-bottom: 2px solid transparent; background: none; color: var(--muted); cursor: pointer; font: inherit; font-size: .84rem; }
    .client-tab-btn.active { color: var(--primary); border-bottom-color: var(--primary); font-weight: 600; }
    .client-tab-panel[hidden] { display: none; }
```

- [ ] **Step 6: Run tests**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_ia.ClientsMasterDetailTests tests.test_dashboard_ia.ClientDetailSectionsTests`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add mem-mcp/templates/js/clients.js mem-mcp/templates/dashboard.css
git commit -m "feat(clients): tabbed client detail with hamburger actions"
```

### Task 4: Add project detail view

**Files:**
- Modify: `mem-mcp/templates/js/clients.js`

**Interfaces:**
- Consumes: `_contextById`, `_clientMenuItems` pattern, `_renderSharingSection` equivalent for context? (sharing section uses `openShareDialog` for client; project sharing uses context id).
- Produces: `_renderContextCard(ctx, client)`, project branch in `renderClientDetail`.

- [ ] **Step 1: Add `_renderContextCard(ctx, c)`**

Render header (project name, active/shared chips, hamburger menu) and tabs:
- `Items` panel: `<div class="scope-items-panel open" id="scope-items-ctx-${ctx.id}"></div>`
- `Sharing` panel: sharing block for the project (grant list filtered to this context id; share button for context when not shared)

Menu items for project (no write actions when shared): rename, activate/deactivate, share, delete.

- [ ] **Step 2: Add context sharing loader**

Add `_renderContextSharingSection(ctx, c)` and `loadContextSharing(ctx, c)` using the same `/share/grants` or `/share/mine` route and filtering by `ctx.id`.

- [ ] **Step 3: Branch `renderClientDetail`**

When `selectedContextId` is set and found, render `_renderContextCard(ctx, c)`; otherwise render client card as before. After paint, load the right scope items (`ctx-...` for context) and sharing.

- [ ] **Step 4: Make delete/rename project refresh keep selection sensible**

In `deleteContext`/`renameContext`/toggle handlers, if the deleted/renamed context was selected, fall back to its parent client.

- [ ] **Step 5: Run tests**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_ia.ClientsMasterDetailTests tests.test_dashboard_ia.ClientDetailSectionsTests`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add mem-mcp/templates/js/clients.js
git commit -m "feat(clients): add project detail view with tabs"
```

### Task 5: Verify regressions and polish

**Files:**
- Modify: `mem-mcp/templates/dashboard.css` (only if needed)
- Modify: `mem-mcp/tests/test_dashboard_ia.py` (only if a contract assertion needs tightening)

- [ ] **Step 1: Run focused dashboard suites**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_dashboard_ia tests.test_dashboard_split tests.test_dashboard_theme tests.test_mobile_layout`
Expected: PASS.

- [ ] **Step 2: Run sharing-related tests that touch the clients surface**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_sharing tests.test_share_endpoints tests.test_sharing_readpaths`
Expected: PASS (no API behavior changed).

- [ ] **Step 3: Manual smoke checklist (report in completion)**

- Open Clients page: sidebar shows clients and nested projects.
- Click client: detail shows tabbed Items/Sharing/Corrections, hamburger has actions.
- Click project: detail shows tabbed Items/Sharing, hamburger has project actions.
- Mobile width: list/detail toggle still works.
- Shared item: no write actions.

- [ ] **Step 4: Commit any final polish**

```bash
git add -p
git commit -m "fix(clients): polish tabbed clients/projects layout"
```
