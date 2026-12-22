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

The last two classes are the wiring guards the redesign's close-out added:
no browser runs in this repo, so the two ways a template and its script can
drift apart silently are pinned as source-level properties - an inline
handler that names a function no script declares, and an id the JS queries
that no markup, script or documented runtime injector provides.
"""

import ast
import os
import re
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


# --------------------------------------------------------------------------
# Wiring guards: an inline handler must name a declared function, and an id
# the JS queries must exist in the markup or be created at runtime.
# --------------------------------------------------------------------------

_HANDLER = re.compile(r'\bon([a-z]+)\s*=\s*"([^"]*)"')
_CALL = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")
_JS_KEYWORDS = frozenset({"if", "for", "while", "return", "typeof", "function",
                          "switch", "catch", "new", "else", "do", "delete"})
# A name is "declared" when it is bound to a function. Bare data bindings
# (const el = document.getElementById(...)) are deliberately not counted: a
# handler can only call a function.
_DECLARED_FUNCTION = (
    re.compile(r"function\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:function\b|\()"),
    re.compile(r"([A-Za-z_$][\w$]*)\s*=\s*function\b"),
    re.compile(r"window\.([A-Za-z_$][\w$]*)\s*="),
)


def template_files():
    """Every template of the dashboard front end, as source_lookup relpaths.

    dashboard.html is the entry, partials/ its sections, and chat_tab.html
    the chat page it carries (the include stays literal in the expanded
    source, but its handlers are still the page's handlers).
    """
    partial_dir = os.path.join(HERE, "..", "templates", "partials")
    return (["templates/dashboard.html", "templates/chat_tab.html"]
            + ["templates/partials/" + name
               for name in sorted(os.listdir(partial_dir)) if name.endswith(".html")])


def declared_functions(js_text):
    """Every name the dashboard scripts bind to a function.

    Depth is not tracked: a name declared inside a closure counts too. The
    guard's job is to catch a renamed or deleted function, and the browser
    smoke checklist is what proves an inline handler can reach it.
    """
    names = set()
    for pattern in _DECLARED_FUNCTION:
        names.update(pattern.findall(js_text))
    return names


def handler_calls(template_text):
    """{name: the handler that first calls it} for one template text.

    Handlers are the inline ``on<event>="..."`` attributes; the names are
    every call in the body except JS keywords (``if(...)`` is not a call).
    """
    calls = {}
    for match in _HANDLER.finditer(template_text):
        for name in _CALL.findall(match.group(2)):
            if name not in _JS_KEYWORDS:
                calls.setdefault(name, "on%s=%s" % (match.group(1), match.group(2)))
    return calls


def dangling_handlers(templates, js_text):
    """{name: where it is used} for handler calls no script declares."""
    declared = declared_functions(js_text)
    findings = {}
    for path, text in templates.items():
        for name, where in handler_calls(text).items():
            if name not in declared:
                findings.setdefault(name, f"{path}: {where}")
    return findings


class InlineHandlerWiringTests(unittest.TestCase):
    def _templates(self):
        return {path: source_lookup.read(path) for path in template_files()}

    def _js(self):
        return "\n".join(source_lookup.read("templates/js/" + name)
                         for name in script_names())

    def test_every_inline_handler_names_a_declared_function(self):
        """A handler calling a renamed function throws ReferenceError on click."""
        findings = dangling_handlers(self._templates(), self._js())
        self.assertEqual(
            findings, {},
            "an inline handler calls a function no dashboard script declares:\n  "
            + "\n  ".join(f"{name}: {where}" for name, where in sorted(findings.items())))

    def test_the_handler_scan_sees_the_real_handlers(self):
        """Self-check: a regex that stopped matching would make the guard vacuous."""
        calls = {}
        for text in self._templates().values():
            calls.update(handler_calls(text))
        for name in ("init", "switchTab", "toggleTheme", "logout", "switchServiceTab"):
            with self.subTest(name=name):
                self.assertIn(name, calls)

    def test_a_dangling_handler_is_reported(self):
        """The guard's negative case, on a deliberately broken sample."""
        findings = dangling_handlers(
            {"sample.html": '<button onclick="missingFn()">x</button>'},
            "function present() {}\n")
        self.assertEqual(set(findings), {"missingFn"})


_ID_QUERY = re.compile(
    r"\bgetElementById\(\s*([^)]*?)\s*\)"
    r"|(?<![\w$.])el\(\s*([^)]*?)\s*\)")
_QUOTED = re.compile(r"""(['"`])(.*?)\1""")
# The literal start of an id the JS creates, by any of the forms it uses:
# id="..." in a markup string and .id = '...' on a built node. A dynamic
# suffix stops at the first non-id character, leaving its prefix. The
# lookbehind keeps data-id="..." from reading as an id declaration.
_ID_DECLARATION = re.compile(r"""(?:(?<![\w-])id\s*=\s*|\.id\s*=\s*)['"]([A-Za-z0-9_-]+)""")
_MARKUP_ID = re.compile(r'\bid="([^"{}]+)"')
_PARTIAL_INCLUDE = re.compile(r'\{%\s*include\s+"(partials/[^"]+)"\s*%\}')
_INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)

# Ids the JS may query that neither the dashboard source nor the JS itself
# provides, and the runtime injector that provides them. Keep this explicit
# and minimal: a new entry is a claim that something outside dashboard.html
# and its partials creates the element.
RUNTIME_INJECTORS = (
    "templates/chat_tab.html",
)

# Queries whose id is a parameter, not a literal: there is nothing static to
# match them against. Keyed by (file, expression) so a new one cannot hide
# behind an old excuse, and pinned exactly by a test below.
UNRESOLVABLE_QUERIES = {
    ("templates/js/core.js", "taId"):
        "markdown editor helpers: the id is the textarea id the templates pass in",
    ("templates/js/clients.js", "menuId"):
        "the client menu id, built as 'client-menu-' + id beside the row",
    ("templates/js/briefing_actions.js", "id"):
        "forEach over the three new-action ids listed just above it",
    ("templates/chat.js", "id"):
        "el()'s own definition - it forwards the caller's id",
}


def dashboard_markup():
    """dashboard.html with its partial includes expanded - the page the JS sees.

    The chat tab's include stays literal, as in source_lookup.dashboard_source:
    chat_tab.html is a runtime injector (see RUNTIME_INJECTORS), not part of
    this page text.
    """
    def expand(name):
        text = source_lookup.read("templates/" + name)
        return _PARTIAL_INCLUDE.sub(lambda match: expand(match.group(1)), text)
    return expand("dashboard.html")


def id_expressions(js_text):
    """Every expression passed to getElementById(...) or chat's el(...)."""
    return [match.group(1) if match.group(1) is not None else match.group(2)
            for match in _ID_QUERY.finditer(js_text)]


def id_literals(expr):
    """The string literals in one id expression, a template's ${...} cut off.

    Each quote starts a candidate run that ends at the next quote of the
    same kind. A non-greedy pair scan instead loses ``pane-link-form-`` in
    ``' + q('pane-link-form-' + m.id``: its closing quote opens the next
    run, so every quote must be allowed to start one.
    """
    parts = []
    for match in re.finditer(r"""(['"`])""", expr):
        quote, start = match.group(1), match.end()
        end = expr.find(quote, start)
        if end < 0:
            continue
        body = expr[start:end]
        if quote == "`":
            body = body.split("${")[0]
        if body:
            parts.append(body)
    return parts


def exact_id(expr):
    """The id when the expression is exactly one string literal, else None."""
    match = _QUOTED.fullmatch(expr.strip())
    if not match or (match.group(1) == "`" and "${" in match.group(2)):
        return None
    return match.group(2)


def dangling_id_queries(js_sources, markup, injectors):
    """{(file, expr): why} for every id query nothing can provide.

    An id resolves when it is in the markup, when the JS creates it (the
    creation may be dynamic, so a literal query id matches an exact
    declaration and a prefix matches a declaration that starts with it), or
    when a listed runtime injector provides it. Expressions with no literal
    at all must be documented in UNRESOLVABLE_QUERIES.
    """
    all_js = "\n".join(js_sources.values())
    created = _ID_DECLARATION.findall(all_js)
    provided = set(_MARKUP_ID.findall(markup))
    for text in injectors.values():
        provided.update(_MARKUP_ID.findall(text))

    findings = {}
    for path, text in js_sources.items():
        for expr in id_expressions(text):
            ident = exact_id(expr)
            if ident is not None:
                if ident in provided or ident in created:
                    continue
            else:
                parts = id_literals(expr)
                if not parts:
                    if (path, expr.strip()) not in UNRESOLVABLE_QUERIES:
                        findings[(path, expr)] = "no literal id and no documented excuse"
                    continue
                # A compound expression (ternary, concatenation, a template
                # suffix) is satisfied by any one known family: a fully
                # renamed branch still passes here, which is the documented
                # cost of not parsing JS.
                if any(any(candidate.startswith(part) for candidate in provided) or
                       any(candidate.startswith(part) for candidate in created)
                       for part in parts):
                    continue
            findings[(path, expr)] = "no markup, script or injector provides it"
    return findings


class QueriedIdWiringTests(unittest.TestCase):
    def _js_sources(self):
        """Every JS text the dashboard runs, keyed by its path."""
        sources = {"templates/chat.js": source_lookup.read("templates/chat.js")}
        for name in script_names():
            sources["templates/js/" + name] = source_lookup.read("templates/js/" + name)
        page = source_lookup.read("templates/dashboard.html")
        sources["templates/dashboard.html (inline)"] = "\n".join(
            _INLINE_SCRIPT.findall(page))
        return sources

    def _injectors(self):
        return {path: source_lookup.read(path) for path in RUNTIME_INJECTORS}

    def test_every_queried_id_exists_or_is_created(self):
        """A query for a gone id is a silent null - the browser throws later."""
        findings = dangling_id_queries(self._js_sources(), dashboard_markup(),
                                       self._injectors())
        self.assertEqual(
            findings, {},
            "the JS queries an id nothing provides:\n  "
            + "\n  ".join(f"{path}: {expr} - {why}"
                         for (path, expr), why in sorted(findings.items())))

    def test_the_scan_sees_the_real_queries(self):
        """Self-check: an empty scan would make the guard vacuous."""
        expressions = [expr for text in self._js_sources().values()
                       for expr in id_expressions(text)]
        self.assertGreater(len(expressions), 300)
        for expr in ("toast", "page-' + tab", "id"):
            with self.subTest(expr=expr):
                self.assertTrue(any(expr in found for found in expressions))

    def test_every_runtime_injector_is_needed(self):
        """An injector nothing resolves through is a stale allowlist entry."""
        sources, markup = self._js_sources(), dashboard_markup()
        injectors = self._injectors()
        for path in injectors:
            with self.subTest(injector=path):
                without = dangling_id_queries(
                    sources, markup, {p: t for p, t in injectors.items() if p != path})
                with_it = dangling_id_queries(sources, markup, injectors)
                self.assertNotEqual(
                    without, with_it,
                    f"{path} provides nothing the JS queries - drop it from the allowlist")

    def test_every_unresolvable_query_is_documented(self):
        """The parameter-only queries are pinned exactly: no new ones can slip in."""
        found = {(path, expr.strip())
                 for path, text in self._js_sources().items()
                 for expr in id_expressions(text)
                 if not id_literals(expr)}
        self.assertEqual(found, set(UNRESOLVABLE_QUERIES),
                         "a parameter-only id query appeared or disappeared: "
                         "document it in UNRESOLVABLE_QUERIES with a reason")

    def test_a_dangling_id_query_is_reported(self):
        """The guard's negative case, on a deliberately broken sample."""
        findings = dangling_id_queries(
            {"sample.js": "document.getElementById('nowhere');"},
            '<div id="here"></div>', {})
        self.assertEqual(len(findings), 1)
        self.assertIn(("sample.js", "'nowhere'"), findings)


if __name__ == "__main__":
    unittest.main()
