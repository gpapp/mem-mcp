"""Coverage for the dashboard JS split: the page, the files and the whitelist.

The dashboard's one inline script was cut into ordered classic scripts under
``templates/js/``. The line-by-line move against the original script is done:
its fixture-based coverage check was retired when the js files legitimately
diverged from the original (the theme runtime in ``core.js``, the palette in
``graph.js``), and the 2026-12-21 fixture was deleted with it. What remains
here is the wiring that still has to hold:

* Load order: ``core.js`` must be the first script the page runs, and the
  page's ``<script src>`` list must name every file in ``js/`` exactly once --
  a file left on disk but off the page is dead code.
* The header contract: each js file opens with its 3-line index comment
  (path/owner, expects-from, load-time rule).
* The asset whitelist: ``DASHBOARD_ASSETS`` in ``gui.py`` (parsed with AST --
  importing it needs fastapi) must name exactly the js files the page loads
  plus ``dashboard.css``, and the page must link that stylesheet. A js file
  loaded by the page but missing from the whitelist 404s in the browser,
  leaving a whole tab's functions undefined, while every other suite stays
  green.

The load-time rule this split rests on: only ``core.js`` runs executable
top-level statements, and its load-time code references only bindings it
declares itself - a later file's ``let`` read at load time is a TDZ
ReferenceError that ``node --check`` cannot catch.
"""

import ast
import os
import unittest

import source_lookup

HERE = os.path.dirname(os.path.abspath(__file__))
JS_DIR = os.path.join(HERE, "..", "templates", "js")
GUI = os.path.join(HERE, "..", "src", "mem_mcp", "api", "gui.py")
CSS_LINK = '<link rel="stylesheet" href="{{BASE_URL}}/gui/dashboard.css">'
HEADER_LINES = 3


def script_names():
    """The js file names dashboard.html loads, in load order."""
    return source_lookup.dashboard_script_names()


def js_header(name):
    """The first lines of a js file; the header contract is three."""
    path = os.path.join("templates", "js", name)
    return source_lookup.read(path).splitlines()[:HEADER_LINES]


def dashboard_assets():
    """gui.py's DASHBOARD_ASSETS dict, parsed with AST.

    Importing gui would drag in fastapi (and the whole app), so the literal
    dict is read from the source instead -- the same reason test_env_wiring
    lifts specific defs out of it.
    """
    with open(GUI, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "DASHBOARD_ASSETS"
                for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("DASHBOARD_ASSETS is not defined in gui.py")


class DashboardScriptCoverageTests(unittest.TestCase):
    def test_the_page_loads_the_js_files_it_says_it_does(self):
        """Self-check: an empty list would make the wiring tests vacuous."""
        self.assertTrue(script_names(), msg="dashboard.html loads no js/*.js")
        self.assertIn("core.js", script_names())
        self.assertEqual(script_names()[0], "core.js",
                         msg="core.js must be the first dashboard script")

    def test_every_js_file_opens_with_its_three_line_header(self):
        """The header is the contract for what a file owns, expects and may run.

        Line 1 names the file and the globals it owns, line 2 what it expects
        from other files, line 3 the load-time rule -- a reader (or the next
        task) trusts it to know where a symbol lives.
        """
        for name in script_names():
            with self.subTest(file=name):
                header = js_header(name)
                self.assertEqual(len(header), HEADER_LINES,
                                 msg=f"{name} is shorter than its 3-line header")
                for line in header:
                    self.assertTrue(line.startswith("//"),
                                    msg=f"{name}: header line is not a comment: {line!r}")

    def test_every_js_file_is_loaded_exactly_once(self):
        """The page's <script src> list is exactly js/, core.js first."""
        names = script_names()
        self.assertEqual(names[0], "core.js",
                         msg="core.js must be the first dashboard script")
        self.assertEqual(
            len(names), len(set(names)),
            msg="loaded more than once: "
                + ", ".join(sorted(n for n in set(names) if names.count(n) > 1)))
        on_disk = sorted(n for n in os.listdir(JS_DIR) if n.endswith(".js"))
        self.assertEqual(
            sorted(names), on_disk,
            msg="the page and js/ disagree - a file on disk but not on the page "
                "is dead code, a file on the page but not on disk is a 404:\n  "
                f"page only: {sorted(set(names) - set(on_disk))}\n  "
                f"disk only: {sorted(set(on_disk) - set(names))}")

    def test_the_asset_whitelist_names_every_asset_the_page_loads(self):
        """The whitelist is the one link between the page and the files it runs.

        A js file the page loads but the whitelist omits 404s in the browser --
        a whole tab's functions go undefined -- while the page-vs-disk and
        route-table tests both stay green, so pin the whitelist to the page.
        """
        names = set(script_names())
        self.assertTrue(names,
                        msg="dashboard.html loads no js/*.js: the check would be vacuous")
        assets = dashboard_assets()
        expected = names | {"dashboard.css"}
        self.assertEqual(
            set(assets), expected,
            msg="DASHBOARD_ASSETS and dashboard.html disagree:\n  "
                f"page only (404 in the browser): {sorted(expected - set(assets))}\n  "
                f"whitelist only (dead entry): {sorted(set(assets) - expected)}")
        self.assertEqual(
            set(assets.values()), {"dashboard.css"} | {"js/" + name for name in names},
            msg="a whitelist value does not name the template its key names")
        self.assertIn(
            CSS_LINK, source_lookup.read("templates/dashboard.html"),
            msg="dashboard.html no longer links the whitelisted dashboard.css")


if __name__ == "__main__":
    unittest.main()
