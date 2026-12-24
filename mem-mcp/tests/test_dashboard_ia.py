"""The dashboard shell's information architecture.

The shell is one navigation DOM for two layouts: a desktop sidebar and, on a
phone, a topbar plus a bottom bar whose More button opens that same sidebar as
a drawer. There is no browser here, so what is pinned is the structure a
restyle can silently lose:

  * every surface offers the tabs it is responsible for, exactly once;
  * every nav tab still has a page to switch to -- the chat page is injected
    at runtime from chat_tab.html, so its page id is checked there and its
    injection point here;
  * the admin-only Service tab is gated in every surface it appears in;
  * the two theme toggles live in their real surfaces (mobile topbar, sidebar
    footer) rather than a dead bar;
  * the client filter is a content-level control, not part of the navigation.
"""
import re
import unittest

import source_lookup

SOURCE = source_lookup.dashboard_source()

WORKSPACE_TABS = ("memories", "diary", "live", "chat", "graph")
MANAGE_TABS = ("clients", "actions", "setup")

_ADMIN_OPEN = re.compile(r"\{%\s*if IS_ADMIN\s*%\}")
_ENIF = re.compile(r"\{%\s*endif\s*%\}")


def _region(source, start, end):
    i = source.index(start)
    return source[i:source.index(end, i)]


def _sidebar():
    return _region(SOURCE, '<aside id="sidebar"', "</aside>")


def _topbar():
    return _region(SOURCE, '<header class="topbar"', "</header>")


def _bottombar():
    return _region(SOURCE, '<nav class="bottombar"', "</nav>")


def _main():
    return _region(SOURCE, '<main id="main">', "</main>")


def _tabs(region):
    return re.findall(r'data-tab="([^"]+)"', region)


class ShellSurfacesTest(unittest.TestCase):
    def test_the_shell_carries_the_sidebar_and_mobile_surfaces(self):
        for needle in ('class="shell"', 'id="sidebar"', 'class="topbar"',
                       'class="bottombar"', 'id="sidebar-backdrop"',
                       'id="sidebar-close"'):
            with self.subTest(needle=needle):
                self.assertTrue(needle in SOURCE, f"{needle} missing from the shell")

    def test_every_surface_offers_every_tab(self):
        sidebar = _tabs(_sidebar())
        bottom = _tabs(_bottombar())
        self.assertEqual(len(sidebar), len(set(sidebar)),
                         "a tab is duplicated in the sidebar")
        # Service sits in the source inside {% if IS_ADMIN %}; whether it
        # renders is the gating test's business, so compare the rest as a set.
        self.assertEqual(set(sidebar) - {"service"},
                         set(WORKSPACE_TABS + MANAGE_TABS))
        self.assertIn("service", sidebar, "Service belongs to the Manage group")
        self.assertEqual(set(bottom), {"memories", "diary", "live", "chat"})

    def test_every_nav_button_keeps_the_tab_contract(self):
        for region in (_sidebar(), _bottombar()):
            for tag in re.findall(r"<button[^>]*>", region):
                if "data-tab=" not in tag:
                    continue
                with self.subTest(tag=tag[:80]):
                    self.assertIn("tab-btn", tag)
                    self.assertIn("nav-item", tag)

    def test_every_nav_tab_has_a_page(self):
        tabs = set(_tabs(_sidebar())) | set(_tabs(_bottombar()))
        # Chat is injected at runtime from chat_tab.html, so its page id is
        # not in the dashboard source at all: check the injection point and
        # the page in the file that provides it instead.
        for tab in sorted(tabs - {"chat"}):
            with self.subTest(tab=tab):
                self.assertTrue(f'id="page-{tab}"' in SOURCE,
                                f"no page for the {tab} nav tab")
        self.assertIn('data-tab="chat"', SOURCE)
        self.assertIn('{% include "chat_tab.html" %}', SOURCE)
        self.assertIn('id="page-chat"',
                      source_lookup.read("templates/chat_tab.html"))

    def test_service_is_admin_gated_everywhere(self):
        occurrences = [m.start() for m in re.finditer(r'data-tab="service"', SOURCE)]
        self.assertTrue(occurrences, "the Service entry is missing from the source")
        for at in occurrences:
            opens = [m.start() for m in _ADMIN_OPEN.finditer(SOURCE) if m.start() < at]
            self.assertTrue(opens, "Service appears outside an IS_ADMIN block")
            closes = [m.start() for m in _ENIF.finditer(SOURCE)
                      if opens[-1] < m.start() < at]
            self.assertFalse(closes, "Service appears after the IS_ADMIN block closed")

    def test_the_pages_stay_inside_main_in_their_old_order(self):
        main = _main()
        order = ("memories", "diary", "live", "graph", "clients", "actions",
                 "setup", "service")
        positions = [main.index(f'id="page-{tab}"') for tab in order]
        self.assertEqual(positions, sorted(positions))

    def test_the_nav_groups_are_labelled(self):
        sidebar = _sidebar()
        for label in ("Workspace", "Manage"):
            with self.subTest(label=label):
                self.assertRegex(sidebar, r'nav-label[^>]*>\s*%s' % label)

    def test_the_more_toggle_lives_once_in_the_bottom_bar(self):
        self.assertEqual(SOURCE.count('id="more-toggle"'), 1)
        self.assertIn('id="more-toggle"', _bottombar())

    def test_both_theme_toggles_live_in_real_surfaces(self):
        # The shell is where the two toggles actually belong: the icon-only
        # one in the mobile topbar, the labeled one in the sidebar footer.
        def toggles(region):
            return len(re.findall(r"<button[^>]*data-theme-toggle", region))
        self.assertEqual(toggles(_topbar()), 1)
        self.assertEqual(toggles(_sidebar()), 1)
        self.assertIn('id="user-badge"', _sidebar())
        self.assertIn("logout()", _sidebar())

    def test_the_client_filter_is_a_content_control_not_nav(self):
        self.assertIn('id="cf-bar"', _main())
        self.assertIn('class="page-filter"', _main())
        self.assertNotIn('id="cf-bar"', _sidebar())
        self.assertNotIn('id="cf-bar"', _bottombar())


_CLIENTS_JS = source_lookup.read("templates/js/clients.js")
_CLIENTS_PAGE = source_lookup.read("templates/partials/page-clients.html")
_CORRECTIONS_JS = source_lookup.read("templates/js/corrections.js")
_DASHBOARD_CSS = source_lookup.read("templates/dashboard.css")


_SETUP_PAGE = source_lookup.read("templates/partials/page-setup.html")


class SetupSectionsTests(unittest.TestCase):
    """The Setup page is three functional sections behind a sticky index.

    Setup used to be one stream of cards: connection instructions, access
    keys, troubleshooting, the live-transcription key and the skills list.
    The regroup keeps every control reachable and groups it by what the
    reader came for, with an anchor index -- no JS, so nothing can switch
    sections that the tab runtime does not already know about.
    """

    SECTIONS = ("setup-connect", "setup-access", "setup-skills")
    # Every id a form, a renderer or an onclick handler addresses today.
    # A pure regroup moves markup; it must not orphan one of these.
    CONTROLS = (
        "mcp-connect-cmd", "mcp-connect-json",
        "psk-label", "psk-expiry", "psk-create-btn", "psk-status",
        "psk-new", "psk-new-value", "psk-list", "session-list",
        "asr-token-state", "asr-token-form", "asr-token-input",
        "asr-token-save", "asr-token-test", "asr-token-clear",
        "asr-token-hint", "skills-list",
    )

    def _section(self, name):
        start = _SETUP_PAGE.index(f'id="{name}"')
        later = [s for s in self.SECTIONS if s != name
                 and _SETUP_PAGE.find(f'id="{s}"', start) != -1]
        end = min((_SETUP_PAGE.index(f'id="{s}"', start) for s in later),
                  default=len(_SETUP_PAGE))
        return _SETUP_PAGE[start:end]

    def test_the_three_sections_exist_in_order(self):
        positions = [_SETUP_PAGE.index(f'id="{name}"') for name in self.SECTIONS]
        self.assertEqual(positions, sorted(positions),
                         "Connect, Access and Skills are out of order")

    def test_the_index_links_to_each_section(self):
        index = _region(_SETUP_PAGE, 'id="setup-index"', "</nav>")
        self.assertLess(_SETUP_PAGE.index('id="setup-index"'),
                        _SETUP_PAGE.index('id="setup-connect"'),
                        "the index belongs above the sections it navigates")
        for name in self.SECTIONS:
            with self.subTest(section=name):
                self.assertIn(f'href="#{name}"', index)

    def test_the_index_is_sticky_and_collapses_on_a_phone(self):
        desktop = _DASHBOARD_CSS[:_DASHBOARD_CSS.index("@media (max-width: 900px)")]
        self.assertRegex(desktop, r"\.setup-index\s*\{[^}]*position:\s*sticky",
                         "the index scrolls away instead of staying with the page")
        mobile = _DASHBOARD_CSS[_DASHBOARD_CSS.index("@media (max-width: 900px)"):
                               _DASHBOARD_CSS.index("@media (max-width: 640px)")]
        self.assertRegex(mobile, r"\.setup-index\s*\{[^}]*flex-direction:\s*row",
                         "the index is still a tall column on a phone")
        self.assertRegex(mobile, r"\.setup-index\s*\{[^}]*overflow-x:\s*auto",
                         "a row of links that cannot scroll is cut off on a narrow phone")

    def test_every_control_id_survives_the_regroup(self):
        for control in self.CONTROLS:
            with self.subTest(control=control):
                self.assertIn(f'id="{control}"', _SETUP_PAGE)

    def test_each_section_owns_its_content(self):
        connect = self._section("setup-connect")
        for needle in ("mcp-connect-cmd", "mcp-connect-json",
                       "When a client refuses to connect", "Check it by hand"):
            with self.subTest(section="connect", needle=needle):
                self.assertIn(needle, connect)
        access = self._section("setup-access")
        for needle in ("psk-list", "session-list", "asr-token-form"):
            with self.subTest(section="access", needle=needle):
                self.assertIn(needle, access)
        skills = self._section("setup-skills")
        self.assertIn("skills-list", skills)
        self.assertNotIn("psk-list", skills,
                         "the skills section swallowed the access section")


def _js_function(source, name):
    """One top-level JS function's source, by brace matching.

    The dashboard is a template served as plain JS files, so ``ast`` cannot
    read it, and a substring search for a name would also match the call
    sites in onclick handlers - which is how a guard on a renderer ends up
    asserting about its caller.
    """
    marker = f"function {name}("
    start = source.find(marker)
    if start == -1:
        raise AssertionError(f"{name} is not defined")
    depth, index = 0, source.index("{", start)
    while index < len(source):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
        index += 1
    raise AssertionError(f"unbalanced braces in {name}")


class ClientsMasterDetailTests(unittest.TestCase):
    """The Clients page is a master-detail layout, not a stack of cards.

    Left is one searchable client list; right is the selected client's detail:
    a chip header and four sections (projects, sharing, corrections, danger).
    Every action the old card offered buttons for has to stay reachable -- now
    behind the row's ``...`` menu -- and a shared client stays read-only.
    """

    # Declared in clients.js itself.
    CLIENT_ACTIONS = (
        "createClient", "createProjectFor", "renameClient", "renameContext",
        "toggleClient", "toggleContext", "toggleCrossClient", "deleteClient",
        "deleteContext",
    )
    # Declared beside it (sharing.js / corrections.js); the Clients page owns
    # the call sites that make them reachable.
    CROSS_FILE_ACTIONS = ("openShareDialog", "openClientCorrections")

    def test_the_page_is_master_detail(self):
        for needle in ('id="client-search"', 'id="client-list"',
                       'id="client-detail"', 'class="clients-layout"',
                       'id="client-back"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, _CLIENTS_PAGE)

    def test_every_client_action_is_still_reachable(self):
        for name in self.CLIENT_ACTIONS:
            with self.subTest(action=name):
                self.assertIn(f"function {name}(", _CLIENTS_JS,
                              f"{name} was dropped from clients.js")
        for name in self.CROSS_FILE_ACTIONS:
            with self.subTest(action=name):
                self.assertIn(f"function {name}(", SOURCE,
                              f"{name} is no longer declared anywhere")
                self.assertIn(name + "(", _CLIENTS_JS,
                              f"the Clients page no longer calls {name}")

    def test_the_detail_renders_the_tabbed_content(self):
        body = _js_function(_CLIENTS_JS, "_renderClientCard")
        for marker in ('class="client-tabs"', 'data-tab="items"', 'data-tab="sharing"', 'data-tab="corrections"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, body)
        self.assertIn("function renderClientDetail(", _CLIENTS_JS)

    def test_sidebar_renders_project_rows_and_selects_them(self):
        row = _js_function(_CLIENTS_JS, "_renderClientRow")
        self.assertIn("client-tree-project", row)
        self.assertIn("selectContext(", row)
        self.assertIn("function selectContext(", _CLIENTS_JS)
        self.assertIn("renderClientDetail(", _js_function(_CLIENTS_JS, "selectContext"))

    def test_project_detail_renders_items_and_sharing_tabs(self):
        body = _js_function(_CLIENTS_JS, "_renderContextCard")
        for marker in ('data-tab="items"', 'data-tab="sharing"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, body)
        self.assertNotIn('data-tab="corrections"', body)

    def test_the_detail_has_a_single_entry_point(self):
        self.assertIn("function renderClientDetail(", _CLIENTS_JS)
        self.assertIn("function selectClient(", _CLIENTS_JS)
        self.assertIn("renderClientDetail(",
                      _js_function(_CLIENTS_JS, "selectClient"),
                      "selectClient does not go through renderClientDetail, so "
                      "later sections would need a second plumbing path")

    def test_no_action_button_sits_directly_in_a_client_row(self):
        row = _js_function(_CLIENTS_JS, "_renderClientRow")
        buttons = re.findall(r"<button[^>]*>", row)
        self.assertTrue(buttons, "the row has no button at all")
        for tag in buttons:
            with self.subTest(tag=tag[:80]):
                self.assertIn("menu-btn", tag,
                              "the row grows an action button instead of the menu")
        for handler in ("toggleClient(", "toggleContext(", "renameClient(",
                        "renameContext(", "deleteClient(", "deleteContext(",
                        "toggleCrossClient(", "openShareDialog(",
                        "openClientCorrections("):
            with self.subTest(handler=handler):
                self.assertNotIn(handler, row,
                                 f"a write action is inlined into the client row: {handler}")

    def test_the_row_menu_opens_the_menu_popover(self):
        row = _js_function(_CLIENTS_JS, "_renderClientRow")
        self.assertIn('class="menu-btn"', row)
        self.assertIn("_toggleClientMenu(this", row)
        self.assertIn('class="menu"', row)
        toggle = _js_function(_CLIENTS_JS, "_toggleClientMenu")
        self.assertIn("hidden = false", toggle,
                      "the popover is never shown")
        self.assertIn("hidden = true",
                      _js_function(_CLIENTS_JS, "_closeClientMenus"),
                      "the popover is never hidden again")

    def test_a_shared_client_renders_read_only(self):
        menu = _js_function(_CLIENTS_JS, "_clientMenuItems")
        self.assertIn("const clientActions = c.shared ? '' : `", menu)
        self.assertIn("if (c.shared)", menu,
                      "the shared branch is gone, so the owned actions render for a grantee")
        ctx = _js_function(_CLIENTS_JS, "_renderContextRow")
        self.assertIn("const canWrite = !c.shared && !x.shared;", ctx,
                      "a context of a shared client still renders write actions")
        self.assertIn("const menuItems = canWrite ?", ctx)

    def test_load_clients_keeps_the_shared_state_contract(self):
        body = _js_function(_CLIENTS_JS, "loadClients")
        self.assertIn("clientListCache = clients", body)
        self.assertIn("clientActiveMap[c.id] = c.effectiveActive !== false", body)

    def test_mobile_detail_open_hides_the_list_and_shows_the_detail(self):
        mobile = _DASHBOARD_CSS[_DASHBOARD_CSS.index("@media (max-width: 900px)"):]
        self.assertRegex(
            mobile, r"\.clients-layout\.detail-open \.clients-sidebar\s*\{[^}]*display:\s*none",
            "the master list is still visible under the opened detail")
        self.assertRegex(
            mobile, r"\.clients-layout\.detail-open \.clients-main\s*\{[^}]*display:\s*flex",
            "the detail pane is not released when a row is selected")
        self.assertIn("classList.add('detail-open')",
                      _js_function(_CLIENTS_JS, "selectClient"))
        self.assertIn("classList.remove('detail-open')",
                      _js_function(_CLIENTS_JS, "clientBack"))



    def test_project_grant_reload_refreshes_the_active_project_panel(self):
        body = _js_function(_CLIENTS_JS, "_reloadClientSharing")
        self.assertIn("selectedContextId", body,
                      "project grant edits/revokes reload only the client panel")
        self.assertIn("loadContextSharing(", body)

    def test_render_preserves_active_tab_on_rerender(self):
        body = _js_function(_CLIENTS_JS, "renderClientDetail")
        self.assertIn("data-client-tab-btn", body)
        self.assertIn("activeTab", body,
                      "rerender always resets to Items and drops the user's tab")
class ClientDetailSectionsTests(unittest.TestCase):
    """The detail's Sharing and Corrections sections are working panels.

    Task 11 left the seam: ``_renderSharingSection`` /
    ``_renderCorrectionsSection`` emit stable containers and
    ``renderClientDetail`` is the one entry point. These tests pin what fills
    them: one grants table for the client and its projects, an inline
    corrections panel rather than a second overlay, and the shared-with-me
    list kept in the master column. The flag-off and shared-client gates are
    asserted here too, because both are invisible in a screenshot - the
    controls simply work against routes that answer 404/403.
    """

    def test_the_sharing_table_has_the_exact_headers(self):
        body = _js_function(_CLIENTS_JS, "renderClientSharing")
        self.assertEqual(re.findall(r"<th>([^<]*)</th>", body),
                         ["Target", "Shared with", "Permission"])

    def test_the_sharing_table_covers_the_client_and_its_projects(self):
        grants = _js_function(_CLIENTS_JS, "_clientGrants")
        self.assertIn("g.target_id", grants)
        self.assertIn("c.contexts", grants,
                      "a grant on one of the client's projects is not in the table")
        table = _js_function(_CLIENTS_JS, "renderClientSharing")
        self.assertIn("_sharedTargetName(g.target_type, g.target_id)", table,
                      "grant rows resolve their target through the one name helper")

    def test_the_grant_loader_uses_the_existing_routes(self):
        body = _js_function(_CLIENTS_JS, "loadClientSharing")
        self.assertIn("api.get('share/grants')", body)
        self.assertIn("api.get('share/mine')", body)
        routes = set(re.findall(r"api\.(?:get|post|put|patch|delete)\('([^']+)'", body))
        self.assertEqual(routes, {"share/grants", "share/mine"},
                         "the detail must not invent a new endpoint")

    def test_a_shared_client_gets_a_read_only_grant_table(self):
        table = _js_function(_CLIENTS_JS, "renderClientSharing")
        self.assertIn("const canEdit = !c.shared;", table,
                      "the table no longer knows the client is read-only")
        cell = _js_function(_CLIENTS_JS, "_grantPermissionCell")
        self.assertIn("if (!canEdit", cell,
                      "the editable controls render for a grantee")
        # The write controls live only in that helper, so a shared client
        # reaches them only through the gate asserted above.
        self.assertIn("changeClientGrant(", cell)
        self.assertIn("revokeClientGrant(", cell)

    def test_sharing_controls_are_withheld_when_the_flag_is_off(self):
        body = _js_function(_CLIENTS_JS, "_renderSharingSection")
        self.assertIn("if (!SHARING_ENABLED) return", body)
        self.assertLess(body.index("if (!SHARING_ENABLED)"),
                        body.index("openShareDialog("),
                        "a share control is emitted before the flag is checked")
        self.assertIn("if (!el || !SHARING_ENABLED) return;",
                      _js_function(_CLIENTS_JS, "loadClientSharing"),
                      "with sharing off the detail still calls a route that answers 404")

    def test_the_corrections_panel_is_inside_the_detail(self):
        section = _js_function(_CLIENTS_JS, "_renderCorrectionsSection")
        self.assertIn('id="client-corrections-body"', section)
        self.assertIn("renderClientCorrections(", section)
        self.assertNotIn("corrections-overlay", section,
                         "the detail mounts the overlay instead of an inline panel")
        panel = _js_function(_CORRECTIONS_JS, "renderClientCorrections")
        for element_id in ("client-corrections-wrong", "client-corrections-right",
                           "client-corrections-list", "client-corrections-apply",
                           "client-corrections-preview"):
            self.assertIn(element_id, panel)
        self.assertNotIn('id="corrections-', panel,
                         "the inline panel copies the overlay markup instead of owning its own")

    def test_the_inline_panel_reuses_the_overlay_logic(self):
        # One implementation per operation, parameterised by surface.
        for shared in ("_loadCorrectionsOn", "_renderCorrectionsOn",
                       "_addCorrectionOn", "_editCorrectionOn",
                       "_deleteCorrectionOn", "_previewCorrectionsOn",
                       "_applyCorrectionsOn"):
            self.assertIn(f"function {shared}(", _CORRECTIONS_JS,
                          f"{shared} is missing, so one surface has its own copy")
        self.assertIn("_loadCorrectionsOn('overlay')",
                      _js_function(_CORRECTIONS_JS, "loadCorrections"))
        self.assertIn("_loadCorrectionsOn('inline')",
                      _js_function(_CORRECTIONS_JS, "loadInlineCorrections"))
        # The overlay entry points the Live toolbar calls survive.
        for name in ("openCorrections", "addCorrection", "editCorrection",
                     "deleteCorrection", "previewCorrections", "applyCorrections"):
            self.assertIn(f"function {name}(", _CORRECTIONS_JS)

    def test_the_detail_loads_its_sections_after_painting(self):
        body = _js_function(_CLIENTS_JS, "renderClientDetail")
        self.assertIn("loadClientSharing(c)", body)
        self.assertIn("loadInlineCorrections()", body)

    def test_the_overlays_stay_at_body_level(self):
        main_end = SOURCE.index("</main>")
        self.assertGreater(SOURCE.index('id="share-overlay"'), main_end,
                           "the share overlay is inside a page, so it renders on that tab only")
        self.assertGreater(SOURCE.index('id="corrections-overlay"'), main_end,
                           "the corrections overlay is inside a page, so the "
                           "client page cannot open it while Live is showing")

    def test_shared_with_me_is_a_section_of_the_list_column(self):
        main_at = _CLIENTS_PAGE.index('class="clients-main"')
        self.assertIn('id="shared-with-me"', _CLIENTS_PAGE[:main_at])
        self.assertNotIn('id="shared-with-me"', _CLIENTS_PAGE[main_at:],
                         "the shared-with-me list drifted into the detail column")


_SERVICE_PAGE = source_lookup.read("templates/partials/page-service.html")
_CORE_JS = source_lookup.read("templates/js/core.js")


class ServiceSubTabsTests(unittest.TestCase):
    """The Service page is five sub-tabs, not one stream of admin tools.

    Users and Models were already panels; the old Data panel held three
    unrelated jobs -- maintenance, backup and the audit log -- that an admin
    opens for different reasons. The split is a pure regroup: every id a
    form, a renderer or an onclick handler addresses has to survive exactly
    once, and the one switcher has to know exactly the five panel names.
    """

    PANELS = ("users", "models", "backup", "maintenance", "audit")
    # Every id a form, a renderer or an onclick handler addresses today.
    # A pure regroup moves markup; it must not orphan or duplicate one.
    CONTROLS = (
        # users
        "users-table", "signup-state",
        # models
        "models-meta", "models-table", "models-unload-all-btn", "models-note",
        # backup
        "backup-keep", "backup-schedule", "backup-now-btn",
        "backup-refresh-btn", "backup-status", "savepoint-list",
        # maintenance
        "reclassify-btn", "reclassify-status", "reclassify-track", "reclassify-bar",
        "dedup-category", "dedup-threshold", "dedup-max-cluster",
        "dedup-scan-btn", "dedup-status", "dedup-clusters",
        "consistency-btn", "repair-btn", "consistency-status", "consistency-issues",
        # audit
        "audit-log",
    )

    def _panel(self, name):
        start = _SERVICE_PAGE.index(f'id="service-{name}"')
        later = [s for s in self.PANELS if s != name
                 and _SERVICE_PAGE.find(f'id="service-{s}"', start) != -1]
        end = min((_SERVICE_PAGE.index(f'id="service-{s}"', start) for s in later),
                  default=len(_SERVICE_PAGE))
        return _SERVICE_PAGE[start:end]

    def test_the_five_panels_exist(self):
        for name in self.PANELS:
            with self.subTest(panel=name):
                self.assertEqual(_SERVICE_PAGE.count(f'id="service-{name}"'), 1,
                                 f"service-{name} is missing or duplicated")

    def test_the_switcher_knows_exactly_the_five_names(self):
        match = re.search(r"SERVICE_TABS\s*=\s*\[([^\]]*)\]", _CORE_JS)
        self.assertIsNotNone(match, "SERVICE_TABS is not declared in core.js")
        names = re.findall(r"'([^']+)'", match.group(1))
        self.assertEqual(names, list(self.PANELS),
                         "SERVICE_TABS and the sub-tab panels have drifted apart")
        # switchServiceTab() toggles `active` on `#page-service .mode-toggle
        # button`, so every sub-tab button must stay inside that one toggle.
        toggle = _region(_SERVICE_PAGE, '<div class="mode-toggle', "</div>")
        for name in self.PANELS:
            with self.subTest(panel=name):
                self.assertIn(f'id="svc-tab-{name}"', toggle,
                              f"no sub-tab button for {name}")
                self.assertIn(f"switchServiceTab('{name}')", toggle,
                              f"the {name} button does not switch to its panel")

    def test_the_sub_tab_persists_and_a_stale_name_falls_back(self):
        self.assertRegex(_CORE_JS, r"serviceTab:\s*serviceTab",
                         "the open sub-tab is not saved with the session state")
        self.assertRegex(_CORE_JS, r"SERVICE_TABS\.indexOf\(state\.serviceTab\)",
                         "a persisted sub-tab name is trusted without validation, "
                         "so a renamed panel would come back blank")

    def test_every_moved_control_id_survives_exactly_once(self):
        for control in self.CONTROLS:
            with self.subTest(control=control):
                self.assertEqual(SOURCE.count(f'id="{control}"'), 1,
                                 f"{control} was dropped or duplicated by the regroup")

    def test_each_panel_owns_its_content(self):
        users = self._panel("users")
        for needle in ("users-table", "signup-state"):
            with self.subTest(panel="users", needle=needle):
                self.assertIn(needle, users)
        models = self._panel("models")
        for needle in ("models-table", "models-unload-all-btn"):
            with self.subTest(panel="models", needle=needle):
                self.assertIn(needle, models)
        backup = self._panel("backup")
        for needle in ("savepoint-list", "backup-now-btn", "backup-schedule"):
            with self.subTest(panel="backup", needle=needle):
                self.assertIn(needle, backup)
        maintenance = self._panel("maintenance")
        for needle in ("reclassify-btn", "dedup-scan-btn", "consistency-btn",
                       "repair-btn"):
            with self.subTest(panel="maintenance", needle=needle):
                self.assertIn(needle, maintenance)
        self.assertNotIn("savepoint-list", maintenance,
                         "the backup panel is duplicated into maintenance")
        audit = self._panel("audit")
        self.assertIn("audit-log", audit)


_ACTIONS_PAGE = source_lookup.read("templates/partials/page-actions.html")


def _class_tokens(markup):
    """Every class token in markup, as whole words.

    A substring match is wrong here: a word-boundary regex for ``card``
    matches inside ``actions-card`` because a hyphen is a non-word character,
    so a guard written that way passes on a class the page never has.
    """
    return {token for group in re.findall(r'class="([^"]+)"', markup)
            for token in group.split()}


def _tag(markup, pattern):
    match = re.search(pattern, markup)
    return match.group(0) if match else ""


class ActionsPageRestyleTests(unittest.TestCase):
    """The Actions page is a restyle only, built from the component vocabulary.

    It was the last page carrying its own inline layout styles. An inline
    style beats the stylesheet at any specificity, so a themed component can
    never reach it -- the restyle moves every one of them into a named class.
    Nothing about the page's behavior changes: the ids the action register
    renderer and the onclick handlers address are the contract, and the Add
    control keeps the shared button intent.
    """

    # Every id briefing_actions.js addresses inside this page.
    CONTROLS = ("my-actions-card", "my-actions-list", "new-action-text",
                "new-action-owner", "new-action-due")

    def test_the_controls_keep_their_ids(self):
        for control in self.CONTROLS:
            with self.subTest(control=control):
                self.assertEqual(_ACTIONS_PAGE.count(f'id="{control}"'), 1,
                                 f"{control} was dropped or duplicated")

    def test_no_inline_style_is_left(self):
        self.assertNotIn(
            "style=", _ACTIONS_PAGE,
            "an inline style outranks the stylesheet, so the themed rule "
            "for that box never applies")

    def test_the_page_is_built_on_the_component_classes(self):
        # Whole-token membership on the element itself: `\bcard\b` would also
        # match `actions-card`, so the guard has to read the class attribute
        # as words, not as a substring of the tag.
        card = _tag(_ACTIONS_PAGE, r'<[^>]*\bid="my-actions-card"[^>]*>')
        self.assertTrue(card, "the register card is missing from the page")
        self.assertIn("card", _class_tokens(card),
                      "the register card lost its .card component class")
        add = _tag(_ACTIONS_PAGE, r'<button[^>]*onclick="createActionItem\(\)"[^>]*>')
        self.assertTrue(add, "the Add control is missing from the page")
        self.assertLessEqual(
            {"btn", "btn-primary", "btn-sm"}, _class_tokens(add),
            "the Add control is no longer the shared primary button")

    def test_every_class_it_uses_is_defined_in_the_stylesheet(self):
        for token in sorted(_class_tokens(_ACTIONS_PAGE)):
            with self.subTest(token=token):
                self.assertRegex(
                    _DASHBOARD_CSS, r'\.%s(?![\w-])' % re.escape(token),
                    f".{token} is used in the page but never styled")


_BRIEFING_ACTIONS_JS = source_lookup.read("templates/js/briefing_actions.js")


class ActionRegisterStylingTests(unittest.TestCase):
    """The commitment register renders classed markup, not inline styles.

    The register is built in two places -- the compact row list in the client
    panel and the Actions tab table -- and both carried hardcoded colors and
    one-off paddings in their template literals. An inline style outranks the
    themed stylesheet, so the overdue red stayed light-mode red in dark mode
    and no theme could restyle those buttons. The visual decisions move to
    classes; the ids and the onclick handlers the renderer emits do not change.
    """

    RENDERERS = ("renderActionRows", "renderActionTable")
    # The classes the restyle introduces. Listing them is the contract: each
    # one has to be emitted and styled, or the markup silently loses its look.
    CLASSES = ("action-due", "is-overdue", "action-btn", "actions-register",
               "actions-register-row", "actions-register-nowrap",
               "actions-register-end")

    def _renderer(self, name):
        return _js_function(_BRIEFING_ACTIONS_JS, name)

    def test_no_raw_color_literal_in_the_register(self):
        for name in self.RENDERERS:
            with self.subTest(renderer=name):
                self.assertEqual(
                    re.findall(r"#[0-9a-fA-F]{3,8}\b", self._renderer(name)), [],
                    "a hardcoded color cannot follow the theme")

    def test_no_inline_style_in_the_register(self):
        for name in self.RENDERERS:
            with self.subTest(renderer=name):
                self.assertNotIn(
                    "style=", self._renderer(name),
                    "an inline style outranks the themed rule for that box")

    def test_the_register_classes_are_emitted_and_styled(self):
        markup = "\n".join(self._renderer(name) for name in self.RENDERERS)
        for token in self.CLASSES:
            with self.subTest(token=token):
                self.assertIn(token, markup,
                              f".{token} is part of the register contract but "
                              f"the renderer no longer emits it")
                self.assertRegex(
                    _DASHBOARD_CSS, r'\.%s(?![\w-])' % re.escape(token),
                    f".{token} is emitted but never styled")


if __name__ == "__main__":
    unittest.main()
