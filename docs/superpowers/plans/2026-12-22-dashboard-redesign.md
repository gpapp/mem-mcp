# Dashboard Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the dashboard a fresh minimalist shell (sidebar + mobile bottom nav), real dark mode, mobile-first polish on Memories/Diary/Live/Chat, and a coherent IA for Clients, Setup and Service - without changing what any feature does.

**Architecture:** The front end stays one Jinja entry template (`mem-mcp/templates/dashboard.html`) including `partials/*.html`, one stylesheet `dashboard.css` (chat reuses its tokens in `chat.css`), and ordered classic scripts in `js/` sharing one global scope (`core.js` first, no ES modules). Work proceeds in layers: tokens and theming, then the shell, then components, then IA - each task leaves the suite green.

**Tech Stack:** Jinja2 templates, plain CSS custom properties, classic vanilla JS, Python `unittest` source-level tests (no browser/jsdom in this repo).

**Spec:** `docs/superpowers/specs/2026-12-22-dashboard-redesign-design.md`

## Global Constraints

- Classic scripts only, one shared global scope, `core.js` first, no ES modules, no bundler.
- Every dashboard asset is served through the `DASHBOARD_ASSETS` whitelist in `mem-mcp/src/mem_mcp/api/gui.py`. Adding a file = page + disk + whitelist in the SAME commit (`tests.test_dashboard_split` pins the whitelist to what the page loads).
- Pages stay `<div id="page-<tab>" class="page">` selected by `.page.active`; `switchTab(tab)` in `core.js` is the one selector; every nav button keeps `.tab-btn` + `data-tab`.
- A tab name persisted in localStorage may outlive its page: unknown tabs must fall back to `memories`, never throw.
- The Chat tab is injected at runtime from `chat_tab.html`/`chat.js`/`chat.css`; the injection point and the `page-chat` id must survive.
- The Service tab renders only when `IS_ADMIN`, in EVERY nav surface (desktop sidebar, mobile drawer, no separate bottom entry beyond More).
- Jinja rules: no doubled braces inside JS; inside `{{ }}` in comments only a bare identifier is allowed; sharing stays gated by `data-sharing-enabled`.
- JS files keep the 3-line header (path/owner, expects-from index, load-time rule) and the load-time rule: no executable top-level statement outside `core.js`.
- Tests run from `mem-mcp/` dotted with the registration flag neutralized:
  `cd mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest -v tests.<suite>`
- Whitespace check after every task: `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.
- No Docker or database access; the deployment is git only.

## Review Focus

Input classes the spec implies but no single task's tests fully exercise - each has a pin in the owning task below:

1. **Nav surface drift** - a tab present in one surface (sidebar, drawer, bottom bar) but missing in another leaves the active state wrong when switching from the surface that lacks it. Pinned by Task 3's all-surfaces test.
2. **Icon replacement inside JS template literals** - a `'` or backtick in an inline SVG string inside a template literal breaks the whole render function silently. Pinned by Task 8's per-file `node --check` after replacement.
3. **Dark-mode contrast regressions** - a hardcoded light color in a component renders unreadable text in dark. Pinned by Task 1's no-raw-color-outside-tokens test plus Task 7's per-component token audit.
4. **Drawer vs desktop state conflicts** - the off-canvas drawer uses `hidden`/transform; `hidden` must keep beating `display` and closing the drawer must not leave a scroll lock on desktop. Pinned by Task 4.
5. **Live notes viewport math under the new shell** - the old `calc(100vh - 140px)` was derived from the old header heights; a wrong height pushes the record controls off screen. Pinned by Task 6.

---

### Task 1: Full token set + dark theme values

**Files:**
- Modify: `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_theme.py` (create)

**Interfaces:**
- Produces: the token vocabulary every later task uses. Semantic color tokens: `--bg`, `--surface`, `--surface-2`, `--border`, `--border-strong`, `--text`, `--muted`, `--primary`, `--primary-soft`, `--on-primary`, `--accent`, `--accent-soft`, `--danger`, `--danger-soft`, `--success`, `--warning`, `--focus-ring`. Shape/motion: `--radius-sm`, `--radius-md`, `--radius-lg`, `--shadow-1`, `--shadow-2`, `--ease`, `--dur`.
- The dark values live in `[data-theme="dark"]`; `:root` holds the light values and `color-scheme: light`.

- [ ] **Step 1: Write the failing test** in `tests/test_dashboard_theme.py`

```python
class TokenTest(unittest.TestCase):
    def test_both_themes_define_the_same_tokens(self):
        css = read dashboard.css
        light = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(css, ":root")))
        dark  = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(css, '[data-theme="dark"]')))
        self.assertEqual(light, dark)

    def test_no_raw_color_outside_the_token_blocks(self):
        css = dashboard.css minus the ":root" and '[data-theme="dark"]' blocks
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", css), [])

    def test_color_scheme_declared(self):
        assert "color-scheme: light" in root block; "color-scheme: dark" in dark block
```

(`_block` is a small helper returning the text of one `selector { ... }` block.)

- [ ] **Step 2: Run it to verify it fails** - `MEM_REGISTRATION_ENABLED= ... -m unittest tests.test_dashboard_theme` → FAIL: no `[data-theme="dark"]` block.
- [ ] **Step 3: Tokenize `dashboard.css`** - replace every remaining literal (`#fff`, `#fffbeb`, `#fde68a`, `#b45309`, `#d97706`, `#1f2937`, `rgba(...)` shadows, ...) with the nearest semantic token, add the dark block with readable dark values, and declare `color-scheme` in both blocks. No visual redesign yet: light values stay what today's site looks like.
- [ ] **Step 4: Run the test + the dashboard-reading suites** - `tests.test_dashboard_theme tests.test_dashboard_split tests.test_mobile_layout tests.test_share_endpoints` → all PASS.
- [ ] **Step 5: Commit** - `dashboard: tokenize the stylesheet and add a dark theme block`.

### Task 2: Theme switch (head script, toggle, persistence)

**Files:**
- Modify: `mem-mcp/templates/dashboard.html`, `mem-mcp/templates/js/core.js`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_theme.py`

**Interfaces:**
- Produces: `applyTheme(theme)` and `toggleTheme()` in `core.js`; storage key `mv-theme` (values `light`/`dark`); every theme button carries `data-theme-toggle`; `document.documentElement.dataset.theme` is the single source of truth.
- Consumes: Task 1's `[data-theme="dark"]` token block.

- [ ] **Step 1: Write the failing test**

```python
def test_head_script_precedes_the_stylesheet(self):
    html = dashboard.html source
    self.assertLess(html.index("mv-theme"), html.index("/gui/dashboard.css"))

def test_head_script_reads_storage_then_media(self):
    head = html[html.index("<script>")..html.index("</script>")]
    assert "mv-theme" in head; "prefers-color-scheme" in head; "dataset.theme" in head

def test_core_declares_the_toggle(self):
    js = core.js source
    assert "function applyTheme" in js; "function toggleTheme" in js; "mv-theme" in js
    html.count("data-theme-toggle") >= 2  # topbar (mobile) + sidebar footer
```

- [ ] **Step 2: Run it to verify it fails** - no head script, no functions.
- [ ] **Step 3: Implement** - the inline head script (before the stylesheet link): read `localStorage.getItem('mv-theme')`, else `matchMedia('(prefers-color-scheme: dark)').matches`, set `document.documentElement.dataset.theme` immediately. In `core.js`: `applyTheme(theme)` sets the attribute, persists, updates every `[data-theme-toggle]`'s `aria-pressed`/label, and dispatches `document.dispatchEvent(new CustomEvent('themechange', {detail: {theme}}))` so canvas-based views can redraw; `toggleTheme()` flips from the current attribute; a `matchMedia(...).addEventListener('change', ...)` applies the OS value only while nothing is stored. `graph.js` listens for `themechange` and re-reads its node/edge palette from `getComputedStyle`. Add the two toggle buttons (icon button in the mobile topbar, labeled button in the sidebar footer).
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_dashboard_split` → PASS.
- [ ] **Step 5: Commit** - `dashboard: add the theme switch with pre-paint application`.

### Task 3: The shell markup (sidebar, drawer, bottom bar, topbar)

**Files:**
- Modify: `mem-mcp/templates/dashboard.html`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_theme.py`, `mem-mcp/tests/test_mobile_layout.py`

**Interfaces:**
- Produces: `.shell` wrapper; `#sidebar` containing brand, two `.nav-group`s with `.nav-label`s (*Workspace*: memories, diary, live, chat, graph; *Manage*: clients, actions, setup, service-if-admin), `.sidebar-foot` (status widget host, theme toggle, `#user-badge`, logout); `.topbar` (mobile: brand, `#more-toggle`, theme toggle); `.bottombar` (mobile: memories, diary, live, chat + `#more-toggle`); `#sidebar-backdrop`; `#sidebar-close`.
- Every nav button keeps `class="tab-btn nav-item"` + `data-tab="<tab>"`. Page ids and their order are unchanged. The client filter (`#cf-bar`) moves into a content-level filter row above the pages.
- Consumes: Task 2's toggle buttons.

- [ ] **Step 1: Write the failing test**

```python
def test_every_surface_offers_every_tab(self):
    # each .tab-btn nav item appears once per surface it belongs to, with the same data-tab set
    sidebar_tabs = tabs in #sidebar
    bottom_tabs  = tabs in .bottombar
    self.assertEqual(sidebar_tabs, {"memories","diary","live","chat","graph","clients","actions","setup"} | ({"service"} if IS_ADMIN else set()))
    self.assertEqual(bottom_tabs, {"memories","diary","live","chat"})

def test_every_nav_tab_has_a_page(self):
    for tab in sidebar_tabs: assert f'id="page-{tab}"' in expanded source

def test_service_is_admin_gated_everywhere(self):
    every occurrence of data-tab="service" is inside IS_ADMIN
```

- [ ] **Step 2: Run it to verify it fails** - the old `.tabs` bar fails the surface assertions.
- [ ] **Step 3: Implement the markup** - replace `<nav>` + `.tabs` with `.shell` > `#sidebar` + `<main>` + `.bottombar` + `.topbar`; move every page include inside `<main id="main">`; keep the include order; keep `{% if IS_ADMIN %}` around the Service entry; move `#cf-bar` into a `.page-filter` row at the top of `<main>`. Add the drawer skeleton CSS in `dashboard.css` (desktop: sidebar always visible, bottombar/topbar hidden; mobile: inverse) with no behavior yet.
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_mobile_layout tests.test_dashboard_split` → PASS (repoint any test that read the old `.tabs` bar where-only).
- [ ] **Step 5: Commit** - `dashboard: replace the tab bar with a sidebar shell and mobile bottom bar`.

### Task 4: Drawer behavior and nav active-state sync

**Files:**
- Modify: `mem-mcp/templates/js/core.js`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_theme.py`

**Interfaces:**
- Produces: `openSidebar()`, `closeSidebar()`, `_syncNavActive(tab)` in `core.js`. `switchTab(tab)` sets `.active` on every `.tab-btn` whose `data-tab` matches (all surfaces at once) and closes the drawer on mobile. Escape closes; backdrop click closes; focus returns to `#more-toggle`.
- Consumes: Task 3's ids/classes.

- [ ] **Step 1: Write the failing test** - `_syncNavActive` called from `switchTab`; `openSidebar`/`closeSidebar` declared; the Escape handler exists in the drawer code; the persisted-unknown-tab fallback (`Unknown tab ... falling back to memories`) still present.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - drawer open toggles `.open` on `#sidebar` and unhides `#sidebar-backdrop`; close reverses it. CSS: on desktop the drawer classes are inert; on mobile `#sidebar` is off-canvas via transform and `.open` slides it in. Body scroll lock only while open on mobile, removed on close and on resize to desktop.
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_mobile_layout` → PASS.
- [ ] **Step 5: Commit** - `dashboard: wire the mobile drawer and cross-surface active state`.

### Task 5: One status widget in the sidebar

**Files:**
- Modify: `mem-mcp/templates/js/status_ui.js`, `mem-mcp/templates/dashboard.html`
- Test: `mem-mcp/tests/test_mobile_layout.py` (the widget tests)

**Interfaces:**
- Produces: `#status-widget-host` in `.sidebar-foot`; `status_ui.js` mounts exactly ONE widget there (today: one per left rail).
- Consumes: Task 3's sidebar.

- [ ] **Step 1: Rewrite the widget tests** to the new contract: exactly one `.status-widget` in the source, inside `#status-widget-host`; no widget inside any rail; the host takes no flex space of its own; host pinned to the sidebar bottom (`margin-top: auto`).
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - mount once into the host; keep every existing behavior (fingerprint, SSE, unload after validating the live snapshot).
- [ ] **Step 4: Run** - `tests.test_mobile_layout tests.test_status_monitor` → PASS.
- [ ] **Step 5: Commit** - `dashboard: mount a single status widget in the sidebar`.

### Task 6: Page heights under the new shell (dvh)

**Files:**
- Modify: `mem-mcp/templates/dashboard.css`, `mem-mcp/templates/chat.css` (only if it repeats the math)
- Test: `mem-mcp/tests/test_mobile_layout.py`

**Interfaces:**
- Produces: page panes sized against the shell (`height: 100dvh` minus real shell chrome), not `calc(100vh - 140px)`.

- [ ] **Step 1: Write the failing test** - no `100vh` remains in page-height declarations (shell may use `100dvh`); the live page's recording controls are inside the scrollable main.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - re-derive each page's height from the measured shell (sidebar is out of flow on mobile; topbar+bottombar heights are tokens `--topbar-h`/`--bottombar-h`), keep the stacked-pane release rules.
- [ ] **Step 4: Run** - `tests.test_mobile_layout tests.test_live_notes` → PASS.
- [ ] **Step 5: Commit** - `dashboard: size the pages against the new shell with dvh`.

### Task 7: Base component restyle

**Files:**
- Modify: `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_theme.py`

**Interfaces:**
- Produces the final component vocabulary on the tokens: buttons (`.btn`, `.btn-primary`, `.btn-ghost`, `.btn-danger`, `.btn-sm`, `.icon-btn`), `.chip`, `.card`, `.field`/`.input`, `.table`, `.overlay`/`.modal`, `.toast`, `.empty`, `.badge`, `.menu` (the `...` popover used by Clients in Task 11).

- [ ] **Step 1: Write the failing test** - every component block uses `var(--...)` for color, radius, shadow and duration (no literals inside these selectors); both themes stay readable by asserting `--text`/`--surface` have different luminance in each theme (a cheap contrast floor).
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - restyle the components on the token set with the minimalist language (hairline borders, no decorative shadows, 8px radius, 120ms transitions). Keep every class name the JS references.
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_mobile_layout tests.test_share_endpoints` → PASS.
- [ ] **Step 5: Commit** - `dashboard: restyle the base components on the new tokens`.

### Task 8: Inline SVG icon set replaces the emoji

**Files:**
- Modify: `mem-mcp/templates/dashboard.html`, `mem-mcp/templates/partials/*.html`, `mem-mcp/templates/js/core.js` (+ each js file whose template strings render an emoji icon)
- Test: `mem-mcp/tests/test_dashboard_theme.py`

**Interfaces:**
- Produces: `icon(name)` in `core.js` returning an inline `<svg>` string (stroke set, 20px, `aria-hidden="true"`) for: memories, diary, live, chat, graph, clients, actions, setup, service, more, close, sun, moon, search, plus, menu (the `...`), share, trash, edit, check, alert.

- [ ] **Step 1: Write the failing test** - each nav button contains an `<svg` and no emoji; `icon(` is declared in `core.js`; every name used anywhere is defined in the icon map.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - add the icon map; replace nav/heading/button emoji one file at a time. After each JS file: `node --check <file>` (a quote inside a template literal breaks the file silently otherwise).
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_dashboard_split` + `node --check` on every `js/*.js` → PASS.
- [ ] **Step 5: Commit** - `dashboard: replace the emoji with an inline svg icon set`.

### Task 9: Chat onto the shared tokens

**Files:**
- Modify: `mem-mcp/templates/chat.css`, `mem-mcp/templates/chat_tab.html`
- Test: `mem-mcp/tests/test_dashboard_theme.py`

**Interfaces:**
- Consumes: Task 1's tokens (chat already uses `--surface`, `--border`, `--primary`, `--muted`, `--radius`).
- Produces: chat styles that work in both themes; sticky composer on mobile.

- [ ] **Step 1: Write the failing test** - `chat.css` declares no color literals of its own (all `var(--...)` from the dashboard sheet); the composer element carries the mobile sticky class.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - replace its five literals with tokens, restyle the bubbles/composer minimally, add the sticky composer rule at the 900px breakpoint.
- [ ] **Step 4: Run** - `tests.test_dashboard_theme tests.test_chat` → PASS.
- [ ] **Step 5: Commit** - `chat: move the chat styles onto the shared tokens`.

### Task 10: Mobile polish pass

**Files:**
- Modify: `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_mobile_layout.py`

**Interfaces:**
- Produces: 44px minimum touch targets for nav/buttons, `env(safe-area-inset-*)` padding on topbar/bottombar, bottom-bar clearance on `.page` content, comfortable diary editor on small screens.

- [ ] **Step 1: Write the failing test** - the CSS declares a min-height for `.nav-item`/`.btn` at the small breakpoint >= 44px; safe-area insets appear; page content reserves the bottom bar.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** - `tests.test_mobile_layout tests.test_dashboard_theme` → PASS.
- [ ] **Step 5: Commit** - `dashboard: mobile polish for touch targets and safe areas`.

### Task 11: Clients master-detail

**Files:**
- Modify: `mem-mcp/templates/partials/page-clients.html`, `mem-mcp/templates/js/clients.js`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_ia.py` (create)

**Interfaces:**
- Produces: `#client-search`, `#client-list`, `#client-detail`; `selectClient(id)`, `renderClientDetail(client)`; `.client-row` (name, status dot, badges), `.client-detail-head` (chips), `.client-section` with a `<h3>`; per-row `.menu-btn` opening a `.menu` popover. Existing function names (`createClient`, `createProjectFor`, `renameClient`, `renameContext`, `toggleClient`, `toggleContext`, `toggleCrossClient`, `deleteClient`, `deleteContext`, `openShareDialog`, `openClientCorrections`) are kept - only their call sites move.
- Mobile: `.clients-layout.detail-open` hides the list and shows the detail with `#client-back`.

- [ ] **Step 1: Write the failing test** - `#client-detail` exists; every action function name above is still declared in `clients.js`; the detail renders sections titled exactly `Projects & contexts`, `Sharing`, `Corrections`, `Danger zone`; no action button sits directly in a `.client-row`.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - the layout and the detail renderer; keep `loadClients()`, `clientListCache` and the `clientActiveMap` contract; shared clients render read-only (no write actions, as today).
- [ ] **Step 4: Run** - `tests.test_dashboard_ia tests.test_dashboard_split` → PASS.
- [ ] **Step 5: Commit** - `clients: master-detail layout for the client page`.

### Task 12: Client detail sections (sharing table, inline corrections, shared-with-me)

**Files:**
- Modify: `mem-mcp/templates/js/clients.js`, `mem-mcp/templates/js/sharing.js`, `mem-mcp/templates/js/corrections.js`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_ia.py`

**Interfaces:**
- Produces: `renderClientSharing(client)` (a table: target, grantee, permission), `renderClientCorrections(client)` (inline panel; the body-level overlay stays for the Live toolbar), and `#shared-with-me` as a section of `#client-list`.

- [ ] **Step 1: Write the failing test** - the sharing table headers are exactly `Target | Shared with | Permission`; the corrections panel is inside the detail; `#shared-with-me` sits inside the list column; the share overlay still exists at body level.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - reuse `_sharedTargetName` and the existing grant fetching; corrections panel reuses the overlay's loader functions, not its markup.
- [ ] **Step 4: Run** - `tests.test_dashboard_ia tests.test_sharing tests.test_asr_corrections` → PASS.
- [ ] **Step 5: Commit** - `clients: group sharing and corrections into the client detail`.

### Task 13: Setup page sections

**Files:**
- Modify: `mem-mcp/templates/partials/page-setup.html`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_ia.py`

**Interfaces:**
- Produces: `#setup-index` (sticky section index), and sections with ids `setup-connect`, `setup-access`, `setup-skills` - Connect: MCP instructions + troubleshooting; Access: access keys, sessions, live transcription key; Skills: the skills list. Every existing control id (`psk-*`, `asr-token-*`, `mcp-connect-*`, `skills-list`, `session-list`) is preserved.

- [ ] **Step 1: Write the failing test** - the three section ids exist in that order; the index links to each; the preserved id list is intact.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - regroup the cards, no JS change.
- [ ] **Step 4: Run** - `tests.test_dashboard_ia tests.test_env_wiring` → PASS.
- [ ] **Step 5: Commit** - `setup: group the page into connect, access and skills sections`.

### Task 14: Service sub-tabs

**Files:**
- Modify: `mem-mcp/templates/partials/page-service.html`, `mem-mcp/templates/js/service_admin.js`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_ia.py`

**Interfaces:**
- Produces: five sub-tabs via `switchServiceTab(name)` - `users`, `models`, `backup`, `maintenance`, `audit` - with panels `#service-users`, `#service-models`, `#service-backup`, `#service-maintenance`, `#service-audit`. Backup holds the savepoints UI; Maintenance holds reclassify, consistency and dedupe; Audit holds the audit log.

- [ ] **Step 1: Write the failing test** - the five panel ids exist; `switchServiceTab` handles exactly those names; every moved control id (`backup-*`, `savepoint-list`, `reclassify-*`, `dedup-*`, `consistency-*`, `audit-log`, `models-*`, `users-table`, `signup-state`) still appears exactly once.
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - regroup the markup and extend the switcher; no behavior change.
- [ ] **Step 4: Run** - `tests.test_dashboard_ia tests.test_cypher_safety` → PASS.
- [ ] **Step 5: Commit** - `service: split the data tab into backup, maintenance and audit`.

### Task 15: Actions page restyle

**Files:**
- Modify: `mem-mcp/templates/partials/page-actions.html`, `mem-mcp/templates/dashboard.css`
- Test: `mem-mcp/tests/test_dashboard_ia.py`

- [ ] **Step 1: Write the failing test** - the action input ids are unchanged and the page uses the restyled `.card`/`.btn` classes only (no inline styles left in the partial).
- [ ] **Step 2: Run to fail.**
- [ ] **Step 3: Implement** - move inline styles into classes.
- [ ] **Step 4: Run** - `tests.test_dashboard_ia tests.test_action_items` → PASS.
- [ ] **Step 5: Commit** - `actions: restyle the page on the component classes`.

### Task 16: Retire the split fixture contract, close the docs

**Files:**
- Modify: `mem-mcp/tests/test_dashboard_split.py`, delete `mem-mcp/tests/fixtures/dashboard_script_base.js`, `docs/focused-tests.md`, `README.md`, `AGENTS.md`, `task_history.md`, `tasks.md`
- Test: `mem-mcp/tests/test_dashboard_split.py`

**Interfaces:**
- The guards that SURVIVE: load order (`core.js` first, page order == load order), the 3-line header rule, `DASHBOARD_ASSETS` == page scripts + `dashboard.css`, Jinja brace guards, page-vs-disk.
- The guards that RETIRE: the fixture-equality/coverage test (it proved the 2026-12-21 move; the JS is now intentionally edited) and its fixture.

- [ ] **Step 1: Update the tests** - remove the fixture tests and the fixture; keep every surviving guard; add the wiring guards (every inline `onclick="fn(...)` names a function declared in `js/*.js`; every id passed to `getElementById`/`el(` exists in the expanded source or is on the runtime-created allowlist: `page-chat` and the elements `chat.js` creates); add `test_dashboard_theme` and `test_dashboard_ia` to `docs/focused-tests.md` and bump the suite count in `README.md`.
- [ ] **Step 2: Run the whole focused suite** - the full command from AGENTS.md → all PASS.
- [ ] **Step 3: Update the docs** - `AGENTS.md` dashboard paragraph (shell, themes, new suites), `task_history.md` entry for this branch, and `tasks.md` cleanup.
- [ ] **Step 4: Whitespace check** - `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.
- [ ] **Step 5: Commit** - `dashboard: retire the split fixture and document the redesign`.

---

## Browser smoke checklist (the user's step - no browser in this workspace)

1. Every tab opens from the desktop sidebar, and the active state follows.
2. On a phone width: bottom bar switches Memories/Diary/Live/Chat; More opens the drawer with Graph/Clients/Actions/Setup/Service; Escape/backdrop close it.
3. Theme: follows the OS on first visit; the toggle overrides; reload remembers; both themes readable on every page.
4. Memories, Diary, Live notes, Chat are usable one-handed; the chat composer stays visible while typing.
5. Clients: list, search, select a client, per-row menus, sharing table, corrections, back on mobile.
6. Setup: the three sections and the index.
7. Service (admin): the five sub-tabs, each panel showing its controls.
