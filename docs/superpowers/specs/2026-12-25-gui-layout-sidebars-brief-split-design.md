# GUI layout: combined sidebars and full-height client scope panel

## Request

> 1. The collapsible filter on the memories should not collapse the list itself, only the ABC and the categories filter. They should be on the same sidebar.
> 2. Similarly on the diary calendar should be on the same sidebar as the list of entries and the entries should not be hidden on collapse.
> 3. in the clients content the overview/timeline/roster should fill the available screen. When brief is rendered they should split it 50-50

The brief/content split was confirmed as **stacked 50/50** (brief on top,
overview/timeline/roster below).

## Intent

Make the Memories and Diary filter rail a real filter sidebar whose collapse
only hides filter controls, never the records the user is browsing, and let
the client scope panel use the full remaining height of the client detail area
instead of being capped at 320px.

## Goals

- Memories: categories and the ABC filter live together in
  `.memories-sidebar`. Collapsing hides only that filter sidebar; the search
  box, sort control and memories list remain visible. The twistie toggle
  remains reachable while collapsed.
- Diary: calendar and the entries list live in one `.diary-sidebar` (calendar
  section on top, entries below). Collapsing hides only the calendar pager and
  month dates; the entries list, its header and search box remain visible.
- Clients: the overview/timeline/roster panel fills the remaining height of
  `.clients-main` (below the client header and tabs) and scrolls internally.
  When a brief has been rendered, the brief area and the tabbed
  overview/timeline/roster area split that space 50/50, stacked vertically,
  each scrolling independently.

## Non-goals

- No server, API, nginx or localStorage/session-state schema changes.
- No changes to brief generation, job/SSE handling, scope item fetching, or
  link navigation behaviour.
- No real-browser E2E suite; the existing dependency-light source/CSS pins and
  fake-DOM harness remain the proof.
- No change to action-only links, scope chips, editors or other pages.

## Approaches

1. **Filter sidebar + always-visible list, stacked client split (chosen).**
   Move the ABC filter into the Memories sidebar beside categories; merge the
   Diary calendar and entry list into one sidebar; make the client scope panel
   a flex column that grows to fill `.clients-main`, with brief and tabs as
   two 50/50 flex halves when the brief body is populated. Matches the
   existing twistie/sidebar vocabulary and keeps the mobile stacked rules
   intact with targeted updates.
2. Overlay/drawer filters. Rejected: adds a second navigation/dismissal model
   and hides the list context the user explicitly wants to keep visible.
3. Side-by-side brief split. Rejected in favour of the confirmed stacked
   layout, which matches the brief's existing position above the tabs.

## Design

### Memories

- Move `#alphabet-filter` and its heading into `.memories-sidebar` beneath the
  Categories section. The sidebar becomes one scrollable filter area holding
  both filters.
- Keep the `#memories-panel-toggle` twistie in the list column header (always
  visible), relabel it as the filter toggle, and point its `aria-controls` at
  the filter sidebar/alphabet elements. `#sort-order`, search and
  `#memories-list` are never targeted by `panel-collapsed`.
- `.memories-list-col` remains the search/sort + list column; `.memories-main`
  remains the detail pane. Collapsed state hides only the filter sidebar.
- Mobile: sidebar stacks as before when expanded, bounded and scrollable;
  collapsed by default as today. The list gets its existing mobile bound.

### Diary

- Merge `.diary-list-col` content into `.diary-sidebar` (single left sidebar):
  collapsible calendar section (header with `#diary-panel-toggle`, month
  pager, month dates) on top, then entries header (`Entries`, count, New),
  search box and `#diary-dates-list` filling the remaining sidebar height.
- Collapse hides only `.diary-month-pager` and `.diary-month-dates`. Entries
  header, search and list remain visible. The toggle stays in the calendar
  header inside the always-visible sidebar.
- `#diary-dates-list` stays the internal scroll region. Remove the now-redundant
  separate list column from markup, CSS and mobile column/order pins; give the
  combined sidebar a width that fits the entry list (around 340px) and the
  mobile stack a bounded height with internal scrolling.

### Clients

- Make `.clients-main` a non-scrolling flex column (`overflow: hidden` on
  desktop) and `#client-detail` fill it (`flex: 1 1 0; min-height: 0`). The
  detail header and tabs keep their natural height; the active
  `.client-tab-panel[data-tab="items"]` grows (`flex: 1 1 0; min-height: 0;
  display: flex`) so its `.scope-items-panel.open` fills the rest.
- Remove the 320px `max-height` cap from the open scope panel and make it a
  flex column. Group the tab bar and `.scope-panes` in a wrapper so the
  panel can treat "the tabs+panes area" as one unit. `.scope-pane` scrolls
  within its available height.
- Add a class on the scope panel (e.g. `has-brief`) when the brief body is
  populated by `renderBriefResult` (and cleared when a new brief starts or
  the panel reloads). Without the class, the brief button row sits at its
  natural height and the tabs+panes fill the panel. With `has-brief`, the
  brief block and the tabs+panes wrapper each take `flex: 1 1 50%`, both
  `min-height: 0`, with the brief/status/body scrolling internally. Move the
  inline status/body sizing into CSS classes so the flex rules are not
  overridden by inline styles.
- Mobile: keep the existing one-pane master/detail behaviour; relax the
  fixed-height desktop rules where the mobile stack uses auto height so the
  detail still scrolls as one page, while keeping the scope panel usable.

## Tests and docs

- Update `tests/test_mobile_layout.py` pins for the new sidebar markup,
  collapse selectors, Diary single-sidebar structure and mobile stacking; keep
  the twistie/handler/wiring assertions.
- Add/adjust assertions for the scope panel fill + 50/50 split rules and the
  `has-brief` class wiring in the dashboard suites (and any briefing markup
  pins).
- Update `docs/features.md` feature sections (Dashboard/Client Panel
  Navigation, Diary Screen Layout, Meeting-Prep Brief) and, if needed,
  `AGENTS.md`/`task_history.md` after implementation.
