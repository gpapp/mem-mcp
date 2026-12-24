# Clients / Projects Screen Layout (Short Design)

**Date:** 2026-12-24  
**Status:** Approved (user approved option A)

## Intent

Rework the Clients screen so clients and projects are first-class navigation items on desktop, the selected item's content is organized in tabs, and actions are consolidated into a hamburger menu.

## Goals

- Left sidebar (desktop) shows existing clients and their projects as a tree.
- Content pane shows the selected client or project.
- Actions move into a hamburger menu in the content pane header.
- Content is presented in a tabbed layout.
- Mobile keeps the existing list ↔ detail behavior.

## Non-goals / anti-goals

- No change to sharing/corrections/item-loading behavior or data model.
- No change to routes/API.
- No new "Projects" management page.

## Constraints

- Follow existing dashboard patterns (vanilla JS, existing `menu-btn`/menu pattern, existing scope-items/sharing/corrections renderers).
- Keep shared-with-me entries visible; shared/read-only items must not expose write actions.
- Keep desktop/mobile behavior coherent (existing `detail-open` master-detail pattern).

## Approaches considered

- **A (picked):** Real client→project tree in sidebar; selecting a project opens a project-focused detail view with tabs. Actions consolidated into the pane header hamburger menu. Projects become first-class in navigation.
- **B (rejected):** Sidebar lists projects but clicking a project only filters/highlights within the client page. Rejected because it does not give projects a real home and does not match the requested navigation.

## Approved design

### Layout

- **Left sidebar:** searchable list of clients. Each client expands/collapses to show its projects indented beneath it. Clicking a client selects the client; clicking a project selects that project. "Add client" remains at the top of the sidebar. "Shared with me" remains below the list.
- **Content pane:** header shows selected item name + status chips + one hamburger menu (top-right). Below: tabbed content.
- **Mobile:** existing list ↔ detail toggle behavior; selecting a client/project opens detail, back returns to list.

### Content tabs

- **Client selected:** `Items` (client records; the existing browse-items view surfaced as a tab), `Sharing`, `Corrections`.
- **Project selected:** `Items` (project records), `Sharing`. No Corrections tab (corrections are client-scoped).

### Actions (hamburger menu)

- **Client:** Add project, Rename, Activate/Deactivate, Mark/Unmark cross-client, Share, Delete (confirmed destructive action).
- **Project:** Rename, Activate/Deactivate, Share, Delete.
- **Shared/read-only:** menu shows only allowed/read-only information; no write actions.

### Implementation notes (builder discretion)

- Reuse existing render/load functions (`renderClientDetail`/card pieces, scope items, sharing, corrections, menu toggling).
- Keep "Add client" in sidebar as a list/navigation affordance; move selected-item actions to the hamburger menu.
- Add project creation via hamburger action (prompt/inline) rather than an always-visible inline form in the content.
- Preserve current IDs/handlers where practical to limit regression risk; update tests/selectors as needed.
