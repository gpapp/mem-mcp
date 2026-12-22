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


if __name__ == "__main__":
    unittest.main()
