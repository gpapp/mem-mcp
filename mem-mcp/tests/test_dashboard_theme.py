"""Theme contract for the dashboard: the token blocks and the runtime.

The dashboard has two themes: ``:root`` holds the light values and
``[data-theme="dark"]`` the dark ones. There is no browser in this
environment, so what is pinned here is what a review cannot see by eye:

  * the two blocks define exactly the same token set -- a token added to
    one block only silently renders as the other theme's value;
  * every color in a component rule comes from a token -- a raw literal is
    the classic dark-mode regression (light ink on a light surface);
  * each block declares its ``color-scheme`` so native controls and
    scrollbars follow the theme;
  * the vocabulary the later redesign tasks consume actually exists.

The stylesheet is read through ``source_lookup`` so the assertions follow
the file if it ever moves, like the other dashboard-reading suites.

The runtime half pins the switch's wiring: the pre-paint head script must run
before the stylesheet, ``applyTheme``/``toggleTheme`` live in ``core.js`` and
write ``document.documentElement.dataset.theme`` (the single source of truth),
the OS-change listener must not override a stored choice, and the graph must
re-read its canvas palette from the live stylesheet. Source pins cannot tell a
correct handler from one that always applies the OS value, so the same
functions are also executed under a fake DOM in node.
"""
import glob
import os
import re
import unittest

import source_lookup

CSS = source_lookup.read("templates/dashboard.css")
PAGE = source_lookup.read("templates/dashboard.html")
CORE = source_lookup.read("templates/js/core.js")
GRAPH = source_lookup.read("templates/js/graph.js")
# The chat tab is injected at runtime and ships its own sheet through
# chat_manager, so it is read directly rather than through the page source.
CHAT_CSS = source_lookup.read("templates/chat.css")
CHAT_TAB = source_lookup.read("templates/chat_tab.html")

_INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)

# The token vocabulary every later redesign task builds on (the plan's
# Task 1 interface list). Checked per block, so a name present only in one
# theme is caught twice: here and by the equality test below.
REQUIRED_TOKENS = (
    # semantic colors
    "--bg", "--surface", "--surface-2", "--border", "--border-strong",
    "--text", "--muted", "--primary", "--primary-soft", "--on-primary",
    "--accent", "--accent-soft", "--danger", "--danger-soft", "--success",
    "--warning", "--focus-ring",
    # shape and motion
    "--radius-sm", "--radius-md", "--radius-lg",
    "--shadow-1", "--shadow-2", "--ease", "--dur",
)


def _block(css, selector):
    """The text inside one top-level ``selector { ... }`` block."""
    start = css.find(selector)
    if start < 0:
        raise AssertionError(f"no {selector} block in dashboard.css")
    start = css.index("{", start) + 1
    depth = 1
    i = start
    while depth:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
        i += 1
    return css[start:i - 1]


def _without_token_blocks(css):
    """The stylesheet with the two token blocks removed.

    Neither block nests braces, so a non-greedy body match is exact. What
    is left is every component rule, where a raw color is a bug.
    """
    return re.sub(r'(:root|\[data-theme="dark"\])\s*\{[^}]*\}', "", css)


def _js_function(source, name):
    """The body of one ``function name(...) { ... }``, brace-matched."""
    match = re.search(r"function\s+" + re.escape(name) + r"\s*\(", source)
    if not match:
        raise AssertionError(f"no function {name} in the script")
    start = source.index("{", match.end()) + 1
    depth = 1
    i = start
    while depth:
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
        i += 1
    return source[start:i - 1]


def _media_block(css, width):
    """The body of one ``@media (max-width: <width>px)`` block, brace-matched."""
    marker = f"@media (max-width: {width}px)"
    start = css.index(marker)
    start = css.index("{", start) + 1
    depth = 1
    i = start
    while depth:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
        i += 1
    return css[start:i - 1]


# ── The token guard beyond dashboard.css ────────────────────────────────────
# The theme is not only the dashboard sheet: the partials, the scripts and
# the chat sheet all paint, and a literal there is the same dark-mode bug one
# file away. The two standalone pages predate the theme and carry their own
# light-only palettes, so they are exempt by file.
THEMED_SOURCES = (
    "templates/*.html",
    "templates/partials/*.html",
    "templates/js/*.js",
    "templates/chat.css",
)
THEME_EXEMPT = frozenset(("templates/landing.html", "templates/share.html"))
# Neutral black scrims (a modal backdrop and its shadow): identical in both
# themes by design, so they are not a theme leak. Exact strings, not a
# pattern, so a colored literal cannot hide behind them.
ALLOWED_LITERALS = ("rgba(0,0,0,.45)", "rgba(0,0,0,.3)")

_COLOR_LITERAL = re.compile(
    r"#[0-9a-fA-F]{3,4}\b|#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{8}\b|\brgba?\(|\bhsla?\(")
_VAR_REFERENCE = re.compile(r"var\(\s*(--[a-z0-9-]+)")
_HTML_ENTITY = re.compile(r"&#\d+;")


def _themed_sources():
    """Dashboard-serving sources that paint, as mem-mcp-relative paths."""
    root = os.path.dirname(source_lookup.HERE)
    rels = []
    for pattern in THEMED_SOURCES:
        for path in sorted(glob.glob(os.path.join(root, pattern))):
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if rel not in THEME_EXEMPT:
                rels.append(rel)
    return rels


def _defined_tokens(css):
    return set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(css, ":root")))


def _color_literals(text):
    """Raw color literals in a source.

    Character references (``&#10005;`` is a glyph, not a color) and the
    documented neutral scrims are removed first.
    """
    text = _HTML_ENTITY.sub("", text)
    for allowed in ALLOWED_LITERALS:
        text = text.replace(allowed, "")
    return _COLOR_LITERAL.findall(text)


def _undefined_token_refs(text, tokens):
    """Token names a source reads that dashboard.css never defines.

    This covers ``var(--token, fallback)`` -- the fallback wins forever if
    the token is a typo -- and the nested form, where the fallback itself
    reads an undefined token.
    """
    return [name for name in _VAR_REFERENCE.findall(text) if name not in tokens]


class TokenTest(unittest.TestCase):
    def test_both_themes_define_the_same_tokens(self):
        light = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(CSS, ":root")))
        dark = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(CSS, '[data-theme="dark"]')))
        self.assertEqual(light, dark)
        self.assertTrue(light, "the token blocks define no tokens at all")

    def test_no_raw_color_outside_the_token_blocks(self):
        # Hex AND rgba/rgb: the sheet's shadows, overlays and tints are rgba
        # literals, and one left behind is exactly the dark-mode bug.
        self.assertEqual(
            re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(",
                       _without_token_blocks(CSS)),
            [],
        )

    def test_no_raw_color_in_any_dashboard_serving_source(self):
        files = _themed_sources()
        # A glob that stopped matching would make this test green and blind.
        self.assertIn("templates/js/core.js", files)
        self.assertIn("templates/partials/page-graph.html", files)
        for rel in files:
            with self.subTest(file=rel):
                self.assertEqual(
                    _color_literals(source_lookup.read(rel)), [],
                    f"{rel} hardcodes a color instead of reading a token")

    def test_no_reference_to_a_token_dashboard_css_does_not_define(self):
        tokens = _defined_tokens(CSS)
        self.assertTrue(tokens)
        for rel in _themed_sources():
            with self.subTest(file=rel):
                self.assertEqual(
                    _undefined_token_refs(source_lookup.read(rel), tokens), [],
                    f"{rel} reads a token that dashboard.css never defines; "
                    f"any fallback beside it wins forever")

    def test_the_source_guard_flags_a_planted_literal(self):
        # The guard is only worth its green: feed it the shapes it exists to
        # catch and require a hit.
        self.assertEqual(_color_literals("color:#b4453f;"), ["#b4453f"])
        self.assertEqual(_color_literals("background:rgba(0,0,0,.45)"), [],
                         "the neutral scrim allowlist stopped matching")
        self.assertEqual(
            _undefined_token_refs("color:var(--nope, var(--danger))", {"--danger"}),
            ["--nope"])

    def test_color_scheme_declared(self):
        self.assertIn("color-scheme: light", _block(CSS, ":root"))
        self.assertIn("color-scheme: dark", _block(CSS, '[data-theme="dark"]'))

    def test_the_vocabulary_later_tasks_consume_is_present(self):
        for selector in (":root", '[data-theme="dark"]'):
            block = _block(CSS, selector)
            for token in REQUIRED_TOKENS:
                with self.subTest(theme=selector, token=token):
                    self.assertRegex(
                        block, re.escape(token) + r"\s*:",
                        f"{token} is missing from {selector}; later tasks "
                        f"consume the vocabulary by these exact names",
                    )


def head_scripts():
    """The inline scripts in ``<head>``, in page order.

    The pre-paint theme script has to be inline and in the head: a file in
    ``js/`` loads at the end of the body, after the stylesheet it must beat,
    so the page would paint light and then turn dark.
    """
    head = PAGE[:PAGE.index("</head>")]
    return _INLINE_SCRIPT.findall(head)


class ThemeRuntimeTest(unittest.TestCase):
    """The switch's wiring: where the pre-paint script sits, who writes the attribute.

    No browser runs here, so these are source pins.
    ``NodeThemeBehaviourTest`` below executes the same functions under a fake
    DOM to prove they do what the source says.
    """

    def test_head_script_precedes_the_stylesheet(self):
        self.assertLess(PAGE.index("mv-theme"), PAGE.index("/gui/dashboard.css"),
                        "the pre-paint script must run before dashboard.css loads")

    def test_head_script_reads_storage_then_media(self):
        script = "\n".join(head_scripts())
        self.assertTrue(script, "no inline script in <head>")
        for needle in ("mv-theme", "prefers-color-scheme", "dataset.theme"):
            self.assertIn(needle, script)
        self.assertLess(script.index("mv-theme"), script.index("prefers-color-scheme"),
                        "the stored choice must be read before the OS preference")

    def test_core_declares_the_toggle(self):
        for needle in ("function applyTheme", "function toggleTheme", "mv-theme"):
            self.assertTrue(needle in CORE, f"core.js no longer declares {needle!r}")
        self.assertGreaterEqual(PAGE.count("data-theme-toggle"), 2,
                                "one toggle in the topbar and one in the sidebar footer")

    def test_apply_theme_writes_the_root_attribute(self):
        # <html>, never body or a wrapper: color-scheme, the canvas and the
        # scrollbars all follow the root element.
        self.assertTrue("document.documentElement.dataset.theme" in CORE,
                        "applyTheme does not write <html>'s data-theme")
        self.assertFalse("document.body.dataset.theme" in CORE,
                         "the theme attribute belongs on <html>, not <body>")

    def test_apply_theme_announces_the_change_for_canvas_views(self):
        self.assertTrue("new CustomEvent('themechange'" in CORE,
                        "applyTheme does not announce the change")
        self.assertTrue("detail: {theme" in CORE,
                        "the announcement carries no theme detail")

    def test_the_graph_re_reads_its_palette_from_the_live_stylesheet(self):
        # vis draws on a canvas and cannot resolve CSS variables, so a
        # hardcoded palette would stay light in dark mode.
        self.assertTrue("getComputedStyle" in GRAPH,
                        "graph.js hardcodes its palette instead of reading the stylesheet")
        self.assertTrue("themechange" in GRAPH,
                        "graph.js never repaints when the theme changes")

    def test_the_graph_repaints_its_label_ink_on_a_theme_change(self):
        # Font colors are baked into the datasets when they are built, so the
        # themechange repaint must refresh them too: updating only the edge
        # and diary colors leaves the old theme's label ink on the canvas,
        # which is the unreadable-label bug one indirection later.
        font_sites = [line for line in GRAPH.splitlines() if re.search(r"font:\s*\{", line)]
        self.assertGreaterEqual(len(font_sites), 6,
                                "expected every node/edge font site to be a literal")
        for line in font_sites:
            with self.subTest(site=line.strip()):
                self.assertIn("palette.label", line,
                              "a graph font is built without the theme's label color")

        repaint = _js_function(GRAPH, "applyGraphTheme")
        self.assertIn("const palette = graphPalette()", repaint,
                      "the repaint must read the palette after the theme changed")
        nodes_start = repaint.index("graphData.nodes.update")
        edges_start = repaint.index("graphData.edges.update")
        for surface, part in (("nodes", repaint[nodes_start:edges_start]),
                              ("edges", repaint[edges_start:])):
            with self.subTest(surface=surface):
                self.assertIn("font", part,
                              f"the {surface} repaint leaves the baked font color stale")
                self.assertIn("palette.label", part,
                              f"the {surface} repaint does not refresh the label color")


class DrawerWiringTest(unittest.TestCase):
    """The mobile drawer's runtime, pinned at its call sites.

    The drawer is the same sidebar DOM as the desktop rail, so the two
    things a review cannot see by eye are pinned here: ``init`` attaches
    the handlers, and ``switchTab`` writes the active state through the one
    helper that visits every surface. The persisted-unknown-tab fallback is
    re-pinned because the drawer close runs on the same path.
    """

    def test_core_declares_the_drawer_runtime(self):
        for name in ("openSidebar", "closeSidebar", "_syncNavActive", "initSidebar"):
            with self.subTest(name=name):
                self.assertTrue(re.search(r"function\s+" + name + r"\s*\(", CORE),
                                f"core.js no longer declares {name}")

    def test_init_attaches_the_drawer_handlers(self):
        self.assertIn("initSidebar()", _js_function(CORE, "init"),
                      "init never wires the drawer")

    def test_switch_tab_keeps_the_unknown_tab_fallback(self):
        body = _js_function(CORE, "switchTab")
        self.assertIn("Unknown tab", body)
        self.assertIn("falling back to memories", body)
        self.assertIn("tab = 'memories'", body)

    def test_switch_tab_syncs_every_nav_surface_through_the_helper(self):
        body = _js_function(CORE, "switchTab")
        self.assertIn("_syncNavActive(tab)", body)
        self.assertNotIn("querySelectorAll('.tab-btn')", body,
                         "switchTab still mutates the buttons directly; the active "
                         "state must go through _syncNavActive so every surface updates")
        self.assertIn("closeSidebar", body,
                      "a tab chosen from the mobile drawer must close it")

    def test_the_drawer_handles_escape_backdrop_and_focus_return(self):
        body = _js_function(CORE, "initSidebar")
        for needle in ("'Escape'", "more-toggle", "sidebar-backdrop", "closeSidebar()"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        # Closing restores focus to the button that opened the drawer.
        self.assertIn("more-toggle", _js_function(CORE, "closeSidebar"))
        self.assertIn(".focus()", _js_function(CORE, "closeSidebar"))


class DrawerStylesTest(unittest.TestCase):
    """The off-canvas mechanics, pinned where ``hidden`` and ``display`` collide."""

    def test_the_open_drawer_slides_in_on_mobile(self):
        mobile = _media_block(CSS, 900)
        self.assertRegex(mobile, r"#sidebar\s*\{[^}]*transform:\s*translateX\(-100%\)")
        self.assertRegex(mobile, r"#sidebar\.open\s*\{[^}]*transform:\s*translateX\(0\)")

    def test_the_backdrop_is_shown_only_when_unhidden(self):
        mobile = _media_block(CSS, 900)
        self.assertRegex(mobile, r"#sidebar-backdrop\s*\{[^}]*display:\s*block",
                         "without an author display the base display:none keeps the "
                         "backdrop invisible even when core.js unhides it")
        self.assertRegex(mobile, r"#sidebar-backdrop\[hidden\]\s*\{[^}]*display:\s*none",
                         "[hidden] must keep beating the drawer's display")

    def test_the_scroll_lock_is_mobile_only(self):
        mobile = _media_block(CSS, 900)
        self.assertRegex(mobile, r"body\.sidebar-open\s*\{[^}]*overflow:\s*hidden")
        # Desktop is the documented inert case: no rule outside the mobile
        # block may give the drawer's state classes an effect.
        self.assertEqual(CSS.count("body.sidebar-open"), mobile.count("body.sidebar-open"))
        self.assertEqual(CSS.count("#sidebar.open"), mobile.count("#sidebar.open"))



# core.js under a fake DOM, then the cases below. Only core.js is loaded:
# this suite is about the theme runtime, and the other files' load-time code
# is their own contract. The fakes follow core.js's actual host use: the
# theme functions touch documentElement, the toggle buttons, localStorage,
# matchMedia and CustomEvent, and nothing else.
_NODE_HARNESS = r"""
const __events = [];
const __media = [];
const __toggles = [];
function __toggle(id) {
  const el = {
    id: id, attrs: {}, icon: null, label: null,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    querySelector(sel) {
      if (sel === '.theme-toggle-icon') { if (!this.icon) this.icon = {innerHTML: ''}; return this.icon; }
      if (sel === '.theme-toggle-label') { if (!this.label) this.label = {textContent: ''}; return this.label; }
      return null;
    },
  };
  __toggles.push(el);
  return el;
}
__toggle('topbar');
__toggle('sidebar');
const __html = { dataset: {} };
const __store = {};
global.document = {
  documentElement: __html,
  body: { dataset: {} },
  getElementById: (id) => ({
    id: id, textContent: '', dataset: {}, style: {},
    addEventListener() {}, insertAdjacentHTML() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  }),
  querySelectorAll: (sel) => sel === '[data-theme-toggle]' ? __toggles : [],
  addEventListener() {}, removeEventListener() {},
  dispatchEvent(ev) { __events.push(ev); return true; },
};
global.CustomEvent = class {
  constructor(type, init) { this.type = type; this.detail = init && init.detail; }
};
global.window = global;
global.window.location = { href: '' };
global.window.addEventListener = () => {};
global.window.matchMedia = (query) => ({
  matches: false, media: query,
  addEventListener(type, fn) { if (type === 'change') __media.push(fn); },
});
global.localStorage = {
  getItem: (k) => (k in __store ? __store[k] : null),
  setItem: (k, v) => { __store[k] = String(v); },
  removeItem: (k) => { delete __store[k]; },
};
global.marked = { use() {}, parse: (s) => s };
global.fetch = async () => ({
  ok: false, status: 404, statusText: 'Not Found',
  clone() { return this; }, json: async () => ({}),
});
global.navigator = {};

__APP_JS__

const out = {};
const pressed = () => __toggles.map((t) => t.attrs['aria-pressed'] === undefined ? null : t.attrs['aria-pressed']);
const labels = () => __toggles.map((t) => t.attrs['aria-label']);
const announced = () => __events.length ? __events[__events.length - 1].detail.theme : null;
__CASES__
process.stdout.write(JSON.stringify(out));
"""

_THEME_CASES = r"""
// What core.js does at load: sync the buttons with the attribute the head
// script already applied (nothing here, so the light default).
out.loadSync = { pressed: pressed(), labels: labels(),
                 label: __toggles[1].label.textContent,
                 icon: __toggles[0].icon.innerHTML };

applyTheme('dark');
out.applied = { theme: __html.dataset.theme, stored: __store['mv-theme'],
                pressed: pressed(), labels: labels(),
                label: __toggles[1].label.textContent,
                announced: announced() };

toggleTheme();
out.toggled = { theme: __html.dataset.theme, stored: __store['mv-theme'] };

// A system change follows only while nothing is stored.
delete __store['mv-theme'];
__media[0]({ matches: true });
out.osChange = { theme: __html.dataset.theme, stored: __store['mv-theme'] };
__store['mv-theme'] = 'light';
__media[0]({ matches: false });
out.osIgnored = { theme: __html.dataset.theme };
// A value this app never writes is not a choice: the OS must still be followed.
__store['mv-theme'] = 'sepia';
__media[0]({ matches: false });
out.osGarbage = { theme: __html.dataset.theme, stored: __store['mv-theme'] };
"""


class NodeThemeBehaviourTest(unittest.TestCase):
    """applyTheme, toggleTheme and the OS listener, executed rather than spelled.

    The source pins above cannot tell a correct OS handler from one that always
    applies the system value over the user's choice, or a toggle that reads a
    stale variable. Node runs core.js under the fake DOM and the cases read the
    resulting state.
    """

    @classmethod
    def setUpClass(cls):
        import shutil
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not installed; the theme runtime is not executable here")
        cls.out = cls._run(node)

    @staticmethod
    def _run(node):
        import json
        import os
        import subprocess
        import tempfile
        harness = _NODE_HARNESS.replace("__APP_JS__", CORE).replace("__CASES__", _THEME_CASES)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "theme.js")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(harness)
            proc = subprocess.run([node, path], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError("core.js did not load under the fake DOM: "
                                 + proc.stderr.strip()[:400])
        return json.loads(proc.stdout)

    def test_the_buttons_start_in_step_with_the_applied_theme(self):
        # The name is the action, so there is no toggle state to press: a
        # pressed "Switch to dark mode" would say dark is already on.
        self.assertEqual(self.out["loadSync"]["pressed"], [None, None])
        self.assertEqual(self.out["loadSync"]["labels"],
                         ["Switch to dark mode", "Switch to dark mode"])
        self.assertEqual(self.out["loadSync"]["label"], "Dark mode")
        # The glyph is an svg now, not an emoji: the moon is the light-mode action.
        self.assertIn('data-icon="moon"', self.out["loadSync"]["icon"])

    def test_apply_theme_writes_the_root_attribute_persists_and_announces(self):
        self.assertEqual(self.out["applied"]["theme"], "dark")
        self.assertEqual(self.out["applied"]["stored"], "dark")
        self.assertEqual(self.out["applied"]["pressed"], [None, None])
        self.assertEqual(self.out["applied"]["labels"],
                         ["Switch to light mode", "Switch to light mode"])
        self.assertEqual(self.out["applied"]["label"], "Light mode")
        self.assertEqual(self.out["applied"]["announced"], "dark")

    def test_toggle_flips_from_the_current_attribute(self):
        self.assertEqual(self.out["toggled"]["theme"], "light")
        self.assertEqual(self.out["toggled"]["stored"], "light")

    def test_the_os_change_applies_only_while_nothing_is_stored(self):
        self.assertEqual(self.out["osChange"]["theme"], "dark")
        self.assertIsNone(self.out["osChange"].get("stored"),
                          "following the OS must not persist a choice")
        self.assertEqual(self.out["osIgnored"]["theme"], "dark",
                         "a stored choice must win over the OS")
        # An unknown stored value is not a choice; it must not freeze the theme.
        self.assertEqual(self.out["osGarbage"]["theme"], "light")
        self.assertEqual(self.out["osGarbage"]["stored"], "sepia",
                         "an unknown value is left alone, not rewritten")


# core.js again under a fake DOM, this time with the shell elements the
# drawer touches: the sidebar, its backdrop, the More button and the close
# button. The nav surfaces are two .tab-btn elements per tab (sidebar and
# bottom bar) so "all surfaces at once" is observable. The load functions
# live in other scripts in the page; here they are stubs, because this test
# is about the drawer, not about what each page loads.
_DRAWER_HARNESS = r"""
const __listeners = {};
const __mediaListeners = [];
const __focus = [];
let __isMobile = true;

function __classList() {
  const set = new Set();
  return {
    add(c) { set.add(c); },
    remove(c) { set.delete(c); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      const on = force === undefined ? !set.has(c) : !!force;
      if (on) set.add(c); else set.delete(c);
      return on;
    },
  };
}

function __element(id) {
  return {
    id: id, hidden: false, textContent: '', dataset: {}, style: {},
    classList: __classList(),
    addEventListener(type, fn) {
      __listeners[id] = __listeners[id] || {};
      (__listeners[id][type] = __listeners[id][type] || []).push(fn);
    },
    focus() { __focus.push(id); },
    insertAdjacentHTML() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

const __els = {};
['sidebar', 'sidebar-backdrop', 'more-toggle', 'sidebar-close'].forEach(
  (id) => { __els[id] = __element(id); });
__els['sidebar-backdrop'].hidden = true;
const __pages = {};
const __tabEls = [];
['memories', 'diary', 'live', 'chat', 'graph', 'clients', 'actions', 'setup', 'service'].forEach(
  (tab) => {
    __pages['page-' + tab] = __element('page-' + tab);
    __pages['page-' + tab].classList.add('active');
    ['side-' + tab, 'bar-' + tab].forEach((id) => {
      const btn = __element(id);
      btn.dataset.tab = tab;
      __tabEls.push(btn);
    });
  });

global.document = {
  documentElement: { dataset: {} },
  body: { dataset: {}, classList: __classList() },
  getElementById: (id) => __els[id] || __pages[id] || null,
  querySelectorAll: (sel) => {
    if (sel === '.tab-btn') return __tabEls;
    if (sel === '.page') return Object.values(__pages);
    return [];
  },
  addEventListener(type, fn) {
    __listeners['document'] = __listeners['document'] || {};
    (__listeners['document'][type] = __listeners['document'][type] || []).push(fn);
  },
  removeEventListener() {},
  dispatchEvent() { return true; },
};
global.CustomEvent = class {
  constructor(type, init) { this.type = type; this.detail = init && init.detail; }
};
global.window = global;
global.window.location = { href: '' };
global.window.addEventListener = () => {};
global.window.matchMedia = (query) => ({
  get matches() { return query === '(max-width: 900px)' ? __isMobile : false; },
  media: query,
  addEventListener(type, fn) {
    if (type === 'change') __mediaListeners.push({ query: query, fn: fn });
  },
});
global.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
global.marked = { use() {}, parse: (s) => s };
global.fetch = async () => ({
  ok: false, status: 404, statusText: 'Not Found',
  clone() { return this; }, json: async () => ({}),
});
global.navigator = {};

__APP_JS__

function loadMemories() {}
function loadDiary() {}
function loadGraph() {}
function loadClients() {}
function loadMyActions() {}
function switchLiveTab() {}
function loadLiveLanguages() {}
function loadLive() {}
function loadPSKs() {}
function loadAsrToken() {}
function switchServiceTab() {}

initSidebar();

const out = {};
const click = (id) => __listeners[id].click[0]();
const escape = () => __listeners['document'].keydown.forEach((fn) => fn({ key: 'Escape' }));
const activeTabs = () => __tabEls.filter((b) => b.classList.contains('active'))
                                  .map((b) => b.id).sort();
const resize = (isMobile) => {
  __isMobile = isMobile;
  __mediaListeners.filter((l) => l.query === '(max-width: 900px)')
                  .forEach((l) => l.fn({ matches: isMobile }));
};
const state = () => ({
  open: __els['sidebar'].classList.contains('open'),
  backdropHidden: __els['sidebar-backdrop'].hidden,
  bodyLocked: document.body.classList.contains('sidebar-open'),
});

// More opens the drawer and locks the page on mobile.
click('more-toggle');
out.opened = state();

// Escape dismisses it and returns focus to the button that opened it.
__focus.length = 0;
escape();
out.escaped = { state: state(), focus: __focus.slice() };

// A backdrop click dismisses it too.
click('more-toggle');
__focus.length = 0;
click('sidebar-backdrop');
out.backdrop = { state: state(), focus: __focus.slice() };

// So does the drawer's own close button.
click('more-toggle');
__focus.length = 0;
click('sidebar-close');
out.closed = { state: state(), focus: __focus.slice() };

// One tab switch marks the tab active in every surface.
switchTab('diary');
out.synced = activeTabs();

// A tab chosen from the open drawer closes it (focus goes back to More).
click('more-toggle');
__focus.length = 0;
switchTab('graph');
out.chosen = { state: state(), focus: __focus.slice() };

// A persisted tab that no longer exists still falls back instead of throwing.
switchTab('deduplicate');
out.fallback = { tab: activeTab, synced: activeTabs() };

// Growing past the breakpoint releases the lock.
click('more-toggle');
resize(false);
out.desktopResize = state();

// On desktop the drawer classes are inert: opening locks nothing.
click('more-toggle');
out.desktopOpen = state();

process.stdout.write(JSON.stringify(out));
"""


class NodeDrawerBehaviourTest(unittest.TestCase):
    """The open/close/focus paths executed, not spelled.

    A source pin cannot tell an Escape handler that closes the drawer from
    one that merely listens, or a nav sync that updates one surface. Node
    runs core.js and the cases drive the real listeners.
    """

    @classmethod
    def setUpClass(cls):
        import shutil
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not installed; the drawer is not executable here")
        cls.out = cls._run(node)

    @staticmethod
    def _run(node):
        import json
        import os
        import subprocess
        import tempfile
        harness = _DRAWER_HARNESS.replace("__APP_JS__", CORE)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "drawer.js")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(harness)
            proc = subprocess.run([node, path], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError("core.js did not load under the drawer harness: "
                                 + proc.stderr.strip()[:400])
        return json.loads(proc.stdout)

    def test_more_opens_the_drawer_and_locks_the_page_on_mobile(self):
        self.assertEqual(self.out["opened"],
                         {"open": True, "backdropHidden": False, "bodyLocked": True})

    def test_escape_closes_and_returns_focus(self):
        self.assertEqual(self.out["escaped"]["state"],
                         {"open": False, "backdropHidden": True, "bodyLocked": False})
        self.assertEqual(self.out["escaped"]["focus"], ["more-toggle"])

    def test_backdrop_and_close_button_dismiss(self):
        for case in ("backdrop", "closed"):
            with self.subTest(case=case):
                self.assertEqual(self.out[case]["state"],
                                 {"open": False, "backdropHidden": True, "bodyLocked": False})
                self.assertEqual(self.out[case]["focus"], ["more-toggle"])

    def test_active_state_is_written_to_every_surface(self):
        self.assertEqual(self.out["synced"], ["bar-diary", "side-diary"])

    def test_a_chosen_tab_closes_the_drawer(self):
        self.assertEqual(self.out["chosen"]["state"],
                         {"open": False, "backdropHidden": True, "bodyLocked": False})
        self.assertEqual(self.out["chosen"]["focus"], ["more-toggle"])

    def test_unknown_persisted_tab_falls_back_to_memories(self):
        self.assertEqual(self.out["fallback"],
                         {"tab": "memories", "synced": ["bar-memories", "side-memories"]})

    def test_resizing_to_desktop_releases_the_lock(self):
        self.assertEqual(self.out["desktopResize"],
                         {"open": False, "backdropHidden": True, "bodyLocked": False})

    def test_desktop_ignores_the_drawer_classes(self):
        self.assertFalse(self.out["desktopOpen"]["bodyLocked"],
                         "the scroll lock must be mobile-only")


# ── The shared component vocabulary (Task 7) ────────────────────────────────
# Every class name the pages and the JS build their UI from. Later tasks
# consume these selectors, so each one must exist and must paint from the
# tokens -- a hardcoded color here is a dark-mode regression on every page.
COMPONENTS = (
    ".btn", ".btn-primary", ".btn-ghost", ".btn-danger", ".btn-sm", ".icon-btn",
    ".chip", ".card", ".field", ".input", ".table", ".overlay", ".modal",
    ".toast", ".empty", ".badge", ".menu",
)

# The declarations that must never be hardcoded: each has a token, and each
# is exactly what goes stale in the other theme (or on a redesign).
_TOKENISED_PROPERTY = re.compile(
    r"^(color|background|background-color|"
    r"border|border-(?:top|right|bottom|left)(?:-(?:color|width|style))?|"
    r"border-(?:color|width|style|radius)|"
    r"outline|outline-color|box-shadow|transition|animation)$")

# Keywords that are not literals: they mean "no paint" or "inherit".
_KEYWORD_VALUES = ("none", "transparent", "inherit", "currentColor", "0")

# A number that only makes sense as a hand-written value: a color, a px
# length or a duration. `var(--token)` matches none of them.
_RAW_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|\b\d+(?:\.\d+)?m?s\b")


def _rules(css):
    """Every ``selector { declarations }`` pair, token blocks excluded."""
    return re.findall(r"([^{}]+)\{([^{}]*)\}", _without_token_blocks(css))


def _component_rules(css):
    """Rules whose selector names at least one of the COMPONENTS classes."""
    wanted = {name[1:] for name in COMPONENTS}
    for selector, body in _rules(css):
        if set(re.findall(r"\.([a-zA-Z][\w-]*)", selector)) & wanted:
            yield selector.strip(), body


def _declarations(body):
    for declaration in body.split(";"):
        if ":" in declaration:
            prop, value = declaration.split(":", 1)
            yield prop.strip(), value.strip()


def _hex_luminance(value):
    """Relative luminance (WCAG) of a hex color, or None if it is not one."""
    match = re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value.strip())
    if not match:
        return None
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    channels = []
    for i in (0, 2, 4):
        c = int(digits[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4)
    return .2126 * channels[0] + .7152 * channels[1] + .0722 * channels[2]


def _token(css, theme, name):
    block = _block(css, theme)
    match = re.search(re.escape(name) + r"\s*:\s*([^;]+);", block)
    if not match:
        raise AssertionError(f"{name} is missing from {theme}")
    return match.group(1).strip()


def _luminance(css, theme, name):
    value = _token(css, theme, name)
    lum = _hex_luminance(value)
    if lum is None:
        raise AssertionError(f"{name} in {theme} is {value!r}, not a hex color")
    return lum


def _contrast(a, b):
    high, low = sorted((a, b), reverse=True)
    return (high + .05) / (low + .05)


class ComponentVocabularyTest(unittest.TestCase):
    """The component set later tasks consume exists and reads the tokens.

    The redesign is layered: this task is where every shared class gets its
    final shape. A component that keeps a literal radius or a `.15s` is not
    just inconsistent -- it is the one value a theme switch cannot change,
    which is how dark mode rots one widget at a time.
    """

    def test_every_component_is_defined(self):
        defined = set()
        for selector, _body in _rules(CSS):
            defined |= set(re.findall(r"\.([a-zA-Z][\w-]*)", selector))
        for name in COMPONENTS:
            with self.subTest(component=name):
                self.assertIn(name[1:], defined,
                              f"{name} is missing; later tasks build their UI from it")

    def test_component_colors_radii_shadows_and_durations_come_from_tokens(self):
        checked = 0
        for selector, body in _component_rules(CSS):
            for prop, value in _declarations(body):
                if not _TOKENISED_PROPERTY.match(prop) or value in _KEYWORD_VALUES:
                    continue
                with self.subTest(selector=selector, property=prop, value=value):
                    self.assertIn("var(--", value,
                                  f"{selector} hardcodes {prop}: {value}")
                    self.assertIsNone(
                        _RAW_LITERAL.search(value),
                        f"{selector} has a literal in {prop}: {value}")
                checked += 1
        self.assertGreater(checked, 15,
                           "the vocabulary check found almost nothing to check")


class ThemeContrastTest(unittest.TestCase):
    """Both themes stay readable -- a cheap contrast floor per token pair.

    There is no browser here, so this is the closest a source test gets to
    "the text is legible": compute the WCAG ratio from the token values.
    """

    THEMES = (":root", '[data-theme="dark"]')

    def test_text_stands_out_from_the_surface(self):
        for theme in self.THEMES:
            with self.subTest(theme=theme):
                ratio = _contrast(_luminance(CSS, theme, "--text"),
                                  _luminance(CSS, theme, "--surface"))
                self.assertGreaterEqual(
                    ratio, 7.0,
                    f"{theme}: --text on --surface is {ratio:.1f}:1; "
                    f"body text needs 7:1")

    def test_the_toast_is_an_inverse_surface_in_both_themes(self):
        for theme in self.THEMES:
            with self.subTest(theme=theme):
                inverse = _luminance(CSS, theme, "--inverse-bg")
                page = _luminance(CSS, theme, "--bg")
                text = _luminance(CSS, theme, "--inverse-text")
                self.assertGreaterEqual(
                    _contrast(text, inverse), 4.5,
                    f"{theme}: toast text on its own surface is unreadable")
                self.assertGreaterEqual(
                    _contrast(inverse, page), 1.5,
                    f"{theme}: the toast does not stand out from the page")
                # A toast is the page inverted: dark on the light theme,
                # light on the dark one. The dark value once went darker
                # than the page, which is how a toast sinks out of sight.
                self.assertEqual(inverse > page, theme != ":root",
                                 f"{theme}: --inverse-bg is on the wrong side of --bg")

    def test_the_badge_ink_is_readable_on_its_surface_in_both_themes(self):
        # .badge-success/.badge-warning paint text on --surface-2; the paint
        # tokens were ~2.3:1/~2.9:1 there, so the text has its own -ink pair.
        for theme in self.THEMES:
            with self.subTest(theme=theme):
                surface = _luminance(CSS, theme, "--surface-2")
                for ink in ("--success-ink", "--warning-ink"):
                    self.assertGreaterEqual(
                        _contrast(_luminance(CSS, theme, ink), surface), 4.5,
                        f"{theme}: {ink} on --surface-2 is unreadable")

    def test_the_graph_edges_and_labels_are_readable_in_both_themes(self):
        # The canvas cannot resolve var(), so graph.js reads tokens back
        # through getComputedStyle. Pin which tokens it reads AND that the
        # pair is readable: an edge token nobody can see is the same bug as
        # a hardcoded color, one indirection later.
        palette = _js_function(GRAPH, "graphPalette")

        def token_for(role):
            match = re.search(role + r":\s*token\('(--[a-z0-9-]+)'\)", palette)
            self.assertIsNotNone(match, f"graphPalette has no {role} color")
            return match.group(1)

        edge, label = token_for("edge"), token_for("label")
        for theme in self.THEMES:
            with self.subTest(theme=theme):
                surface = _luminance(CSS, theme, "--surface")
                self.assertGreaterEqual(
                    _contrast(_luminance(CSS, theme, edge), surface), 3.0,
                    f"{theme}: graph edges ({edge}) vanish on the canvas")
                self.assertGreaterEqual(
                    _contrast(_luminance(CSS, theme, label), surface), 4.5,
                    f"{theme}: graph labels ({label}) are unreadable")


class MobileTargetTest(unittest.TestCase):
    """Interactive controls keep the design's 44px thumb floor on a phone."""

    def _rules_for(self, selector):
        mobile = _media_block(CSS, 900)
        return "\n".join(body for sel, body
                         in re.findall(r"([^{}]+)\{([^{}]*)\}", mobile)
                         if selector in sel)

    def test_the_drawer_close_and_topbar_theme_toggle_are_thumb_sized(self):
        for selector in ("#sidebar-close", ".theme-toggle-compact"):
            with self.subTest(selector=selector):
                body = self._rules_for(selector)
                self.assertTrue(body, f"no mobile rule for {selector}")
                self.assertRegex(body, r"min-height:\s*44px",
                                 f"{selector} is below the 44px thumb floor")
                self.assertRegex(body, r"min-width:\s*44px",
                                 f"{selector} is below the 44px thumb floor")


class LandmarkStructureTest(unittest.TestCase):
    """The sidebar's landmarks say what they are, and the brand keeps a name.

    An <aside> labelled "Main navigation" was the only landmark, so the tab
    groups themselves were not navigable; and a brand that becomes an anchor
    is one icon swap away from having no accessible name at all.
    """

    def test_the_tab_groups_are_a_nav_landmark(self):
        sidebar = PAGE[PAGE.index('<aside id="sidebar"'):PAGE.index("</aside>")]
        match = re.search(r"<nav[^>]*class=\"[^\"]*nav-groups[^\"]*\"[^>]*>", sidebar)
        self.assertIsNotNone(match, "the tab groups are not a nav landmark")
        self.assertIn("aria-label", match.group(0),
                      "an unnamed nav landmark reads as just 'navigation'")
        nav = sidebar[match.start():sidebar.index("</nav>", match.start())]
        for tab in re.findall(r'data-tab="([^"]+)"', sidebar):
            with self.subTest(tab=tab):
                self.assertIn(f'data-tab="{tab}"', nav,
                              f"the {tab} tab is outside the nav landmark")

    def test_each_brand_anchor_has_a_text_accessible_name(self):
        brands = re.findall(r"<a[^>]*class=\"brand\"[^>]*>(.*?)</a>", PAGE, re.S)
        self.assertGreaterEqual(len(brands), 1, "no brand anchor in the page")
        for inner in brands:
            with self.subTest(brand=inner[:40]):
                self.assertIn("Memory Vault", inner,
                              "an icon-only brand anchor has no accessible name")


def _dashboard_files():
    """Every source a dashboard icon can appear in, as mem-mcp-relative paths."""
    root = os.path.dirname(source_lookup.HERE)
    rels = ["templates/dashboard.html"]
    for pattern in ("templates/partials/*.html", "templates/js/*.js"):
        for path in sorted(glob.glob(os.path.join(root, pattern))):
            rels.append(os.path.relpath(path, root).replace(os.sep, "/"))
    return rels


class IconSetTest(unittest.TestCase):
    """The emoji are gone: one svg icon vocabulary serves templates and scripts.

    The Jinja macro and the core.js map are two copies of the same vocabulary
    (the server renders the markup, the renderers build it in the browser), so
    the durable guarantee is that every name used anywhere is defined in both,
    that the nav buttons no longer fall back to a pictograph, and that the
    emitted svg is decorative stroke markup a theme can recolor.
    """

    REQUIRED = (
        "memories", "diary", "live", "chat", "graph", "clients", "actions",
        "setup", "service", "more", "close", "sun", "moon", "search", "plus",
        "menu", "share", "trash", "edit", "check", "alert",
    )

    # Wide on purpose: every pictograph block the dashboard used. One leftover
    # emoji in a nav button fails instead of silently surviving the sweep.
    EMOJI = re.compile(
        "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u25A0-\u25FF\uFE0F]"
    )

    SVG_CONTRACT = (
        "<svg", 'width="20"', 'height="20"', 'viewBox="0 0 24 24"',
        'fill="none"', 'stroke="currentColor"', 'aria-hidden="true"',
    )

    @classmethod
    def setUpClass(cls):
        try:
            cls.macro_source = source_lookup.read("templates/partials/icons.html")
        except OSError:
            cls.macro_source = ""
        cls.js_names = set()
        if "const ICON_PATHS = {" in CORE:
            cls.js_names = set(re.findall(
                r"^\s*([a-z-]+):",
                _block(CORE, "const ICON_PATHS = {"), re.M))
        cls.template_names = set(re.findall(
            r"^\s*'([a-z-]+)':", cls.macro_source, re.M))

    def test_the_required_vocabulary_is_defined_in_both_copies(self):
        self.assertIn("{% macro icon(name)", self.macro_source,
                      "no Jinja icon macro for the templates")
        self.assertIn("function icon(name)", CORE,
                      "core.js declares no icon(name) for the renderers")
        self.assertEqual(self.template_names, self.js_names,
                         "the Jinja macro and the core.js map drifted apart")
        for name in self.REQUIRED:
            with self.subTest(name=name):
                self.assertIn(name, self.js_names)

    def test_every_icon_name_used_anywhere_is_defined(self):
        used = {}
        for rel in _dashboard_files():
            text = source_lookup.read(rel)
            for name in re.findall(r"icon\('([a-z-]+)'\)", text):
                used.setdefault(name, set()).add(rel)
        self.assertTrue(used, "nothing calls the icon set at all")
        for name, files in sorted(used.items()):
            with self.subTest(name=name, files=sorted(files)):
                self.assertIn(name, self.js_names,
                              f"{name} is used but missing from core.js")
                self.assertIn(name, self.template_names,
                              f"{name} is used but missing from the macro")

    # The doubled-brace guard allows only a bare identifier inside {{ }}, so a
    # template either calls the macro once in a {% set %} or prints icon_<name>.
    _ICON_REF = re.compile(r"icon\('([a-z-]+)'\)|\{\{ icon_([a-z]+) \}\}")

    def _icon_refs(self, markup):
        return [call or name for call, name in self._ICON_REF.findall(markup)]

    def test_every_nav_button_renders_an_icon_and_no_emoji(self):
        buttons = re.findall(r"<button([^>]*)>(.*?)</button>", PAGE, re.S)
        nav_buttons = [inner for attrs, inner in buttons
                       if "tab-btn" in attrs or "more-toggle" in attrs]
        self.assertGreaterEqual(len(nav_buttons), 10,
                                "the nav lost its buttons")
        for inner in nav_buttons:
            with self.subTest(button=inner.strip()[:40]):
                self.assertTrue(self._icon_refs(inner),
                                "a nav button renders no icon")
                self.assertIsNone(self.EMOJI.search(inner),
                                  f"emoji left in a nav button: {inner!r}")

    def test_each_nav_tab_uses_its_own_icon(self):
        pairs = re.findall(
            r'<button[^>]*data-tab="([^"]+)"[^>]*>(.*?)</button>', PAGE, re.S)
        self.assertGreaterEqual(len(pairs), 10)
        for tab, inner in pairs:
            with self.subTest(tab=tab):
                self.assertIn(tab, self._icon_refs(inner),
                              f"the {tab} tab renders another tab's icon")

    def test_the_macro_renders_a_decorative_stroke_svg(self):
        start = self.macro_source.find("{% macro icon(name)")
        end = self.macro_source.find("endmacro", start)
        self.assertGreater(end, start, "no complete icon macro")
        body = self.macro_source[start:end]
        for needle in self.SVG_CONTRACT:
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_the_icon_function_renders_a_decorative_stroke_svg(self):
        body = _js_function(CORE, "icon")
        for needle in self.SVG_CONTRACT + ('data-icon',):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    # A local named icon shadows the global helper, and the shadow wins in
    # that scope: the renderer then calls a string. node --check cannot see
    # it and no source-level test executes the renderers, so pin the
    # declarations themselves.
    _SHADOW = re.compile(r"\b(?:const|let|var)\s+icon\b|\bcatch\s*\(\s*icon\b")
    _PARAMS = re.compile(
        r"\bfunction\s+[\w$]*\s*\(([^)]*)\)|\(([^)]*)\)\s*=>|\bicon\s*=>")

    def test_the_global_icon_helper_is_never_shadowed(self):
        for rel in _dashboard_files():
            if not rel.endswith(".js"):
                continue
            src = source_lookup.read(rel)
            offenders = [(m.start(), m.group(0))
                         for m in self._SHADOW.finditer(src)]
            for m in self._PARAMS.finditer(src):
                if m.group(0).strip() == "icon =>":
                    offenders.append((m.start(), m.group(0)))
                    continue
                params = m.group(1) if m.group(1) is not None else m.group(2)
                if params and re.search(r"\bicon\b", params):
                    offenders.append((m.start(), m.group(0)))
            for start, text in sorted(offenders):
                line = src[:start].count("\n") + 1
                self.fail(f"{rel}:{line} shadows the global icon() helper "
                          f"with {text!r}; rename the local (e.g. glyph)")

    def test_the_link_renderer_still_calls_the_real_icon_helper(self):
        """Execute renderLinkSection: a shadowed icon is a TypeError, not a pin."""
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        src = source_lookup.read("templates/js/fact_pane.js")
        script = "\n".join([
            "const escHtml = (s) => String(s);",
            "const icon = (name) => '<svg data-icon=\"' + name + '\"></svg>';",
            "function renderLinkSection(m) {"
            + _js_function(src, "renderLinkSection") + "}",
            "const m = {id: 'm1', readOnly: false, links: [",
            "  {direction: 'out', rel: 'REL', target_id: 't1', target_label: 'Fact', target_name: 'Foo'},",
            "  {direction: 'in', rel: 'REL2', target_id: 't2', target_label: 'Diary', target_name: 'Bar'},",
            "]};",
            "const out = renderLinkSection(m);",
            "const missing = ['trash', 'edit'].filter((n) => !out.includes('data-icon=\"' + n + '\"'));",
            "if (missing.length) {",
            "  console.error('missing icons: ' + missing.join(', '));",
            "  process.exit(1);",
            "}",
        ])
        proc = subprocess.run([node, "-e", script], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         "renderLinkSection failed: "
                         + proc.stderr.strip()[:400])


class ChatThemeTest(unittest.TestCase):
    """chat.css reads the dashboard tokens; it declares no values of its own.

    The chat sheet is served by chat_manager at runtime next to the dashboard
    sheet, so it has no token block to fall back on: a raw literal here is a
    color (or a height) the theme switch and the shell cannot change. The
    composer is the one mobile affordance the chat owns -- it must stay
    reachable while the conversation scrolls.
    """

    def _stripped(self):
        # Comments are prose, not paint.
        return re.sub(r"/\*.*?\*/", "", CHAT_CSS, flags=re.S)

    def test_chat_css_declares_no_color_literals_of_its_own(self):
        # Same rule as the dashboard sheet: hex and rgb/rgba are the two ways
        # a literal sneaks in.
        self.assertEqual(
            re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", self._stripped()), [],
            "chat.css declares a color instead of reading the dashboard tokens",
        )

    def test_chat_css_measures_height_in_dvh(self):
        # 32vh/60vh on a phone are the *largest* viewport; the panes then sit
        # under the browser chrome. dvh tracks the visible one (the shell's
        # rule).
        self.assertEqual(
            re.findall(r"\d+vh\b", self._stripped()), [],
            "chat.css measures a height in vh, not dvh",
        )

    def test_the_composer_element_carries_the_class_the_mobile_rule_targets(self):
        self.assertRegex(
            CHAT_TAB, r'id="chat-composer"[^>]*class="[^"]*\bchat-composer\b',
            "the sticky rule targets .chat-composer, which the form no longer has",
        )

    def test_the_composer_is_sticky_on_mobile(self):
        mobile = _media_block(CHAT_CSS, 900)
        self.assertRegex(mobile, r"\.chat-composer\s*\{[^}]*position:\s*sticky")
        self.assertRegex(
            mobile, r"\.chat-composer\s*\{[^}]*bottom:\s*calc\(",
            "the composer is pinned to the viewport edge, which is under the "
            "fixed bottombar; it must clear the bar")
        self.assertRegex(
            mobile, r"\.chat-composer\s*\{[^}]*background:\s*var\(--surface\)",
            "a sticky composer without a surface shows the scrolling messages through",
        )


class EmptyStateTest(unittest.TestCase):
    """One shared empty-state pattern instead of ad-hoc muted paragraphs."""

    def test_the_pattern_is_shared_between_css_and_core(self):
        block = _block(CSS, ".empty-state")
        self.assertIn("var(--muted)", block,
                      "the empty state is not using the muted ink token")
        self.assertIn("function emptyState(", CORE,
                      "core.js declares no emptyState helper")

    def test_the_pattern_is_used_where_lists_render_empty(self):
        users = [rel for rel in _dashboard_files()
                 if rel.endswith(".js")
                 and "emptyState(" in source_lookup.read(rel)
                 and not rel.endswith("core.js")]
        self.assertGreaterEqual(
            len(users), 3,
            "the empty state is still copied ad hoc instead of shared")


class StandalonePagesTest(unittest.TestCase):
    """The landing and share pages carry their own inline palette.

    They are exempt from the token checks (they predate the theme), which is
    exactly why their indigo drifted unnoticed when the dashboard went teal.
    """

    STANDALONE = ("templates/landing.html", "templates/share.html")

    def test_standalone_pages_use_the_teal_primary(self):
        for rel in self.STANDALONE:
            with self.subTest(page=rel):
                page = source_lookup.read(rel)
                self.assertIn("#0f766e", page.lower(),
                              f"{rel} is still on the old indigo palette")
                self.assertNotIn("#4f46e5", page.lower(),
                                 f"{rel} still declares the old indigo primary")

    def test_standalone_pages_use_the_vault_mark(self):
        for rel in self.STANDALONE:
            with self.subTest(page=rel):
                page = source_lookup.read(rel)
                self.assertIn('class="brand-mark"', page,
                              f"{rel} still shows the brain emoji instead of the mark")
                self.assertNotIn("🧠", page,
                                 f"{rel} still contains the brain emoji")

    def test_landing_command_lines_wrap_on_a_narrow_screen(self):
        landing = source_lookup.read("templates/landing.html")
        self.assertIn("white-space: pre-wrap", landing)
        self.assertIn("overflow-wrap: anywhere", landing)

    def test_the_favicon_matches_the_teal_theme(self):
        favicon = source_lookup.read("templates/favicon.svg")
        self.assertIn("#0f766e", favicon.lower())
        self.assertNotIn("#4f46e5", favicon.lower())

    def test_the_dashboard_brand_drops_the_brain_emoji(self):
        self.assertNotIn("🧠", PAGE)
        self.assertEqual(PAGE.count('class="brand-mark"'), 2,
                         "sidebar and topbar brand links must both carry the mark")


if __name__ == "__main__":
    unittest.main()
