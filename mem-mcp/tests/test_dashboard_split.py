"""Coverage for the dashboard JS split: every moved line lands exactly once.

The dashboard's one inline script is being cut into ordered classic scripts
under ``templates/js/``. The shared scope hides a lost or duplicated line
until the browser happens to hit it, so this suite compares the js files
against the original script line by line:

* ``Counter(js lines) - Counter(original lines)`` must be empty - a js file
  may never invent a line or carry one twice;
* ``Counter(original lines) - Counter(js lines)`` must equal exactly the
  inline script still left in ``dashboard.html`` - nothing lost, and nothing
  declared in a js file that was not cut from the page. The final task's
  inline remainder is empty, which makes the full equality assertion.

Blank lines are ignored (they carry no code and file boundaries add them),
and each js file's first three lines are its index comment, dropped before
counting.

A controller-ruled deviation from the pure move is declared in ``DEVIATIONS``
(the original line and the lines that stand in its place) and asserted real on
both sides - a silent edit still fails as a surplus line, a stale entry fails
its own assertion. The fixture is never edited, so the reference stays fixed.

The original script text is committed as a fixture, read once from the base
commit (035099c) of this split, because a test cannot read git history and
the page no longer holds it: the reference must not move while the files do.
The fixture is never edited - if it changes, the check proves nothing.

Top-level function declarations are counted the same way: every name the
original script declares with ``^  (async )?function`` must appear exactly
once across the js files.

Load order is pinned separately: ``core.js`` must be the first script the page
runs, and the page's ``<script src>`` list must name every file in ``js/``
exactly once -- a file left on disk but off the page is dead code that the
coverage check would still count as moved.

The asset whitelist is pinned to the page too: ``DASHBOARD_ASSETS`` in
``gui.py`` (parsed with AST -- importing it needs fastapi) must name exactly
the js files the page loads plus ``dashboard.css``, and the page must link
that stylesheet. A js file loaded by the page but missing from the whitelist
404s in the browser, leaving a whole tab's functions undefined, while every
other suite stays green.

The load-time rule this split rests on: only ``core.js`` runs executable
top-level statements, and its load-time code references only bindings it
declares itself - a later file's ``let`` read at load time is a TDZ
ReferenceError that ``node --check`` cannot catch.
"""

import ast
import os
import re
import unittest
from collections import Counter

import source_lookup

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "dashboard_script_base.js")
JS_DIR = os.path.join(HERE, "..", "templates", "js")
GUI = os.path.join(HERE, "..", "src", "mem_mcp", "api", "gui.py")
CSS_LINK = '<link rel="stylesheet" href="{{BASE_URL}}/gui/dashboard.css">'

# <script src="{{BASE_URL}}/gui/js/core.js"></script> - the name is all this
# suite needs; the URL prefix is the page's wiring, not the coverage fact.
_INLINE_SCRIPT = re.compile(r"<script>\n(.*?)\n</script>", re.S)
_TOP_FUNCTION = re.compile(r"^  (async )?function (\w+)")
HEADER_LINES = 3

# Controller-ruled deviations from the pure move: (js file, the original lines)
# -> the lines that stand in their place. One entry, ruled in review: the whoami
# continuation may run before the rest of the dashboard has executed (the HTML
# parser yields between script executions), so loadMemories is called only
# once it exists. A deviation is not a hole in the coverage check: each one is
# asserted to be real on both sides (the original block exactly once in the
# fixture, the replacement exactly once in its file), so a silent edit still
# fails as a surplus line and a stale entry fails its own assertion.
DEVIATIONS = {
    ("core.js", (
        "    mdEditorMount('diary-content');",
        "    loadMemories();",
    )): (
        "    mdEditorMount('diary-content');",
        "    // May live in a later script when this continuation runs (the page then",
        "    // loads it before onload), so call it only once it exists.",
        "    if (typeof loadMemories === 'function') loadMemories();",
    ),
}


def original_lines():
    """The original inline script's lines, from the committed fixture."""
    with open(FIXTURE, encoding="utf-8") as handle:
        return handle.read().splitlines()


def script_names():
    """The js file names dashboard.html loads, in load order."""
    return source_lookup.dashboard_script_names()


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


def inline_lines():
    """The script text still inline in dashboard.html ([] once it is empty)."""
    page = source_lookup.read("templates/dashboard.html")
    match = _INLINE_SCRIPT.search(page)
    return match.group(1).splitlines() if match else []


def js_lines_by_file():
    """name -> lines of each js file, its 3-line index comment dropped."""
    out = {}
    for name in script_names():
        lines = source_lookup.read(os.path.join("templates", "js", name)).splitlines()
        header = lines[:HEADER_LINES]
        assert len(header) == HEADER_LINES and all(h.startswith("//") for h in header), \
            f"{name} does not open with a 3-line index comment: {header!r}"
        out[name] = lines[HEADER_LINES:]
    return out


def js_lines():
    """Every line the dashboard's js files carry, in load order.

    Controller-ruled deviations are mapped back to the original line, so the
    coverage math compares the script that was cut: a deviation is an asserted
    exception, not a hole in the check.
    """
    out = []
    for name, lines in js_lines_by_file().items():
        text = "\n".join(lines)
        for (filename, original), replacement in DEVIATIONS.items():
            if filename == name:
                text = text.replace("\n".join(replacement), "\n".join(original))
        out.extend(text.splitlines())
    return out


def deviation_problems(testcase, original, files):
    """Assert each declared deviation is real on both sides, and return none.

    A deviation whose original block is not in the fixture exactly once, or
    whose replacement is not in its file exactly once, is stale or was edited
    silently -- either way the exception list no longer describes the files.
    """
    fixture = "\n".join(original)
    for (name, block), replacement in DEVIATIONS.items():
        with testcase.subTest(file=name, lines=block[0]):
            testcase.assertEqual(
                fixture.count("\n".join(block)), 1,
                msg=f"the deviation's original block is not in the fixture "
                    f"exactly once:\n  " + "\n  ".join(block))
            testcase.assertIn(name, files, msg=f"no loaded js file named {name}")
            testcase.assertEqual(
                "\n".join(files[name]).count("\n".join(replacement)), 1,
                msg=f"the replacement for\n  " + "\n  ".join(block)
                    + f"\ndoes not appear exactly once in {name}")


def remainder():
    """Original lines not yet moved into a js file (blank lines ignored)."""
    original = Counter(line for line in original_lines() if line.strip())
    return original - Counter(line for line in js_lines() if line.strip())


def declared_functions(lines):
    """Top-level function names, in order (`^  (async )?function <name>`)."""
    return [match.group(2) for line in lines
            for match in [_TOP_FUNCTION.match(line)] if match]


class DashboardScriptCoverageTests(unittest.TestCase):
    def test_the_page_loads_the_js_files_it_says_it_does(self):
        """Self-check: an empty list would make every coverage test vacuous."""
        self.assertTrue(script_names(), msg="dashboard.html loads no js/*.js")
        self.assertIn("core.js", script_names())
        self.assertEqual(script_names()[0], "core.js",
                         msg="core.js must be the first dashboard script")

    def test_no_js_line_is_invented_or_duplicated(self):
        original = Counter(line for line in original_lines() if line.strip())
        surplus = Counter(line for line in js_lines() if line.strip()) - original
        self.assertEqual(
            surplus, Counter(),
            msg="these lines are in the js files but not in the original script "
                "(invented, or moved twice):\n  "
                + "\n  ".join(f"{count}x {line!r}" for line, count in surplus.items()))

    def test_declared_deviations_are_real_and_not_stale(self):
        """The exception list is verified on both sides, never trusted."""
        deviation_problems(self, original_lines(), js_lines_by_file())

    def test_the_js_files_equal_the_original_script(self):
        """Full equality: every original line is in a js file and the page is bare.

        Compared as multisets, not sequences: the split is by function, so the
        load order reassembles non-contiguous ranges of the original script -
        a line-by-line sequence comparison could never hold. Nothing may be
        left over, and nothing may still be inline.
        """
        inline = Counter(line for line in inline_lines() if line.strip())
        self.assertEqual(
            inline, Counter(),
            msg="dashboard.html still carries an inline <script>; its lines:\n  "
                + "\n  ".join(repr(l) for l in list(inline)[:10]))
        left = remainder()
        self.assertEqual(
            left, Counter(),
            msg="these original script lines are in no js file (lost):\n  "
                + "\n  ".join(f"{count}x {line!r}" for line, count in left.items()))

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

    def test_every_top_level_function_appears_exactly_once(self):
        """One declaration per original function: none lost, none doubled."""
        original = Counter(declared_functions(original_lines()))
        declared = Counter(declared_functions(js_lines()))
        twice = {name: count for name, count in declared.items() if count > 1}
        self.assertEqual(twice, {}, msg=f"declared more than once across js files: {twice}")
        unknown = sorted(set(declared) - set(original))
        self.assertEqual(unknown, [],
                         msg=f"declared in a js file but not in the original: {unknown}")
        missing = sorted(set(original) - set(declared))
        self.assertEqual(missing, [], msg=f"declared in the original but in no js file: {missing}")
        self.assertEqual(declared, original)

    def test_function_declarations_conserve(self):
        original = Counter(declared_functions(original_lines()))
        inline = Counter(declared_functions(inline_lines()))
        in_js = Counter(declared_functions(js_lines()))
        self.assertEqual(in_js + inline, original)

    def test_the_remainder_is_reported(self):
        """Progress, not an assertion: what the next tasks still have to move."""
        left = remainder()
        if left:
            print(f"\n{sum(left.values())} non-blank lines still inline "
                  f"({len(left)} distinct)")


if __name__ == "__main__":
    unittest.main()
