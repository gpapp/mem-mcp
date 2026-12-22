# Dashboard Redesign - Design

**Date:** 2026-12-22
**Status:** Approved in conversation (user: "minimalist approach, Surprise me", "Plan is good", "OK, sdd it")

## Intent

The dashboard looks dated and is desktop-first, and two management pages
have grown into piles of unrelated controls. Make it feel fresh and modern,
work well on a phone, offer dark mode, and give Clients/Setup/Service a
coherent information architecture - without changing what any feature does.

## Goals

- A minimalist visual language, light and dark.
- Mobile-first sanity on the screens used on phones: Memories, Diary,
  Live notes, Chat.
- One navigation shell; the server status widget in exactly one place.
- Clients as master-detail; Setup and Service reorganized by function.

## Non-goals

- `landing.html`, `share.html` and the setup/e-mail templates.
- New product features or new API endpoints; the redesign reuses the
  routes that exist.
- ES modules or a bundler - the front end stays ordered classic scripts
  sharing one global scope.
- Any change to auth, the data model, or server behavior.

## Anti-goals

- A feature silently broken by the redesign (a dead button, an invisible
  control, a page that no longer loads).
- Replacing a pinned behavioral test with a weaker assertion to make it
  pass.
- Dark mode as an afterthought: any hardcoded color left behind is a bug.

## Constraints (from the existing front end)

- `dashboard.html` is a Jinja entry template that includes
  `partials/*.html`, links `dashboard.css`, and loads the ordered classic
  scripts in `js/` (`core.js` first, one shared scope, no ES modules).
- Every dashboard asset is served through the `DASHBOARD_ASSETS`
  whitelist in `mem-mcp/src/mem_mcp/api/gui.py`: adding a file means the
  page, the disk and the whitelist change in the same commit
  (`tests.test_dashboard_split` pins the whitelist to what the page loads).
- Pages stay `<div id="page-<tab>" class="page">` selected by
  `.page.active`; `switchTab(tab)` in `core.js` is the one selector, and
  nav buttons carry `.tab-btn` + `data-tab`. A tab name persisted in
  localStorage may outlive the page and must fall back, not throw.
- The Chat tab is injected at runtime from `chat_tab.html` / `chat.js` /
  `chat.css` (`chat_manager`); the injection point and the `page-chat` id
  must survive.
- The Service tab is rendered only when `IS_ADMIN`, in every nav surface.
- The four chat roles, the two auth gates and every `MEM_*` knob are out
  of scope.

## Approaches Considered

Visual refresh depth:

1. **Tokens only** - new palette and type scale over the existing layout.
   Cheapest, but the dated feel lives in the components; the user would
   barely see the difference. Rejected.
2. **Component refresh** - tokens plus restyled shell and components,
   layout mechanics untouched. Medium risk. Rejected by the user in favor
   of a genuine shell restructure.
3. **Shell redesign** (chosen) - new navigation shell, new components,
   new tokens, plus the IA restructure. Largest scope; legitimately
   rewrites the pinned mobile-layout contract.

Dark mode mechanism:

- A) Follow the OS only. B) Manual switch only. **C) Both** (chosen):
  default follows the OS, the switch overrides and is remembered.

## Design

### Visual language - "quiet paper"

- Near-monochrome surfaces with **one warm accent** used only for active
  nav, primary buttons and focus rings. No gradients, no glass effects.
- Light theme: warm paper neutrals (off-white background, white cards,
  near-black ink). Dark theme: deep charcoal background, slightly lifted
  surfaces, warm off-white ink. Exact values chosen at implementation.
- Hairline 1px borders instead of decorative shadows; 8px radii; a 4px
  spacing grid; 120ms ease transitions on hover/active.
- Typography: Inter (already loaded), scale 11/12/13/14/16/20/24, medium
  weight for labels, tabular numbers for stats, monospace for ids.
- Icons: a small inline SVG stroke set at 20px replaces the emoji in the
  navigation, page headings and icon buttons.

### Shell

- **Desktop (>=900px):** fixed ~220px left sidebar - brand at top; nav
  grouped *Workspace* (Memories, Diary, Live notes, Chat, Graph) and
  *Manage* (Clients, Actions, Setup, Service[admin]); footer row with the
  status widget host, theme toggle, user badge and logout. Content fills
  the rest.
- **Mobile (<900px):** slim top bar (brand, theme toggle) and a bottom
  bar with the four phone-primary tabs plus **More**. More opens the same
  sidebar as an off-canvas drawer (backdrop, Escape, focus return), so
  there is one navigation DOM, not two.
- Nav buttons keep `.tab-btn` + `data-tab`, so `switchTab` and the
  persisted active tab keep working unchanged.
- The status widget mounts once, in the sidebar footer host, instead of
  once per page rail.

### Dark mode

`data-theme="light|dark"` on `<html>`. A tiny inline head script, placed
before the stylesheet link, applies the stored choice (`localStorage`)
or the OS preference before first paint (no flash). The toggle writes the
choice and the attribute; while no choice is stored, a
`prefers-color-scheme` change listener keeps the page in sync. `color-scheme`
is declared so native controls and scrollbars follow.

### Mobile priorities

Memories, Diary, Live notes, Chat get the attention: 44px minimum touch
targets, safe-area insets, `dvh` instead of `100vh` math, bottom-bar
clearance for content, a sticky chat composer, and comfortable diary
editing. Every other page must still work, just with less polish.

### Information architecture

- **Clients - master-detail.** Left: one searchable client list, with
  "Shared with me" as a section of the same list. Right: the selected
  client - header with status chips (active, pinned, cross-client,
  shared-by), then *Projects & contexts* (one row each, actions behind a
  single `...` menu, one explicit add row), *Sharing* (all grants for the
  client and its contexts in one table), *Corrections* (the client's
  mishear corrections inline instead of an overlay), *Danger zone*
  (deactivate, delete). Mobile: list, tap, detail with a back button.
- **Setup - Connect / Access / Skills** on one scrolling page with a
  sticky section index: Connect = MCP instructions + troubleshooting;
  Access = access keys, sessions, live-transcription key; Skills = the
  skills list.
- **Service (admin) - Users / Models / Backup / Maintenance / Audit**
  sub-tabs: Backup = savepoints; Maintenance = reclassify, consistency
  check/repair, dedupe; Audit = the audit log.
- **Actions** - unchanged IA, restyled only.
- The global client filter stays where it is used (Memories/Diary rails),
  restyled as part of the shell.

### Test contracts this redesign rewrites (deliberately)

- `tests.test_dashboard_split`: the fixture-equality test proves the
  2026-12-21 split was a lossless move - meaningless once the JS is
  intentionally edited. It is retired with the fixture; the load-order
  rule, the per-file header rule, the asset whitelist and the page-vs-disk
  checks stay and are extended.
- `tests.test_mobile_layout`: pins today's rail structure (including the
  widget being a child of each rail). Rewritten to the new shell while
  keeping its behavioral invariants: every page is a rail plus a
  scrolling main, `hidden` beats `display`, stacked panes are released,
  scroll containers are bounded, no inline layout styles.
- New `tests.test_dashboard_theme`: both token sets defined, the head
  script ordered before the stylesheet, the storage key and media query,
  the toggle wiring, and the nav-to-page mapping for every tab surface.

## Decisions

**The user decided:** shell redesign (not just components), both dark-mode
mechanisms, minimalist direction with a fresh identity, phone priorities
Memories/Diary/Live/Chat, restructure Clients and the manage pages.

**I decided:** exact palette and spacing values, the icon set, More as an
off-canvas drawer (one nav DOM), the theme toggle in two places sharing
one function, the status widget mounting once, the section groupings
sketched above, and retiring the split fixture test.

**Resolved after the builder check (2026-12-22):**

- *Dark-mode boundary:* JS-rendered colors follow the theme too. The
  graph canvas cannot read CSS variables, so `graph.js` reads its palette
  from `getComputedStyle` and redraws when `applyTheme` dispatches a
  `themechange` event; inline hex left in `diary.js`/`briefing_actions.js`
  is replaced by classes or tokens. The "no hardcoded color" budget covers
  JS, not just the stylesheet.
- *Client filter location:* one control, in the shell filter row above the
  pages - never mirrored per rail, so no state to sync. The mobile layout
  test's "child of the tabs bar" assertion is repointed to that row.
- *Verification bar:* the manual browser checklist stays, and the close-out
  adds automated wiring guards - every inline `onclick` handler resolves
  to a declared JS function, and every id the JS queries exists in the
  markup or is created by a known runtime injector (allowlist).
- *Status widget on mobile:* visible only inside the More drawer - the
  accepted cost of mounting it exactly once.
- *Brand and icons:* the "Memory Vault" name stays (restyled mark); icons
  come from one Jinja macro for templates plus one JS map for renderers.

**Left to the builder:** component-by-component styling and the per-page
polish; the implementation plan pins structure, names and tests.
