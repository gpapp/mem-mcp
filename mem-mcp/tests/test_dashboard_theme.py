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


if __name__ == "__main__":
    unittest.main()
