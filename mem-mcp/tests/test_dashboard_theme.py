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
import re
import unittest

import source_lookup

CSS = source_lookup.read("templates/dashboard.css")
PAGE = source_lookup.read("templates/dashboard.html")
CORE = source_lookup.read("templates/js/core.js")
GRAPH = source_lookup.read("templates/js/graph.js")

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
      if (sel === '.theme-toggle-icon') { if (!this.icon) this.icon = {textContent: ''}; return this.icon; }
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
const pressed = () => __toggles.map((t) => t.attrs['aria-pressed']);
const announced = () => __events.length ? __events[__events.length - 1].detail.theme : null;
__CASES__
process.stdout.write(JSON.stringify(out));
"""

_THEME_CASES = r"""
// What core.js does at load: sync the buttons with the attribute the head
// script already applied (nothing here, so the light default).
out.loadSync = { pressed: pressed(), label: __toggles[1].label.textContent,
                 icon: __toggles[0].icon.textContent };

applyTheme('dark');
out.applied = { theme: __html.dataset.theme, stored: __store['mv-theme'],
                pressed: pressed(), label: __toggles[1].label.textContent,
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
        self.assertEqual(self.out["loadSync"]["pressed"], ["false", "false"])
        self.assertEqual(self.out["loadSync"]["label"], "Dark mode")
        self.assertEqual(self.out["loadSync"]["icon"], "\U0001F319")  # moon

    def test_apply_theme_writes_the_root_attribute_persists_and_announces(self):
        self.assertEqual(self.out["applied"]["theme"], "dark")
        self.assertEqual(self.out["applied"]["stored"], "dark")
        self.assertEqual(self.out["applied"]["pressed"], ["true", "true"])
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


if __name__ == "__main__":
    unittest.main()
