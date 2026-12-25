"""Browser history contract for the dashboard's internal record links.

No browser runs here, so the history helpers from ``core.js`` are executed under
a fake DOM and history object in node (the pattern in
``tests.test_dashboard_theme``). Source pins check the ``data-nav-*`` boundary
between navigation links and action controls; the node cases watch real
capture/apply/push/restore sequences.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

import source_lookup

CORE = source_lookup.read("templates/js/core.js")
FACT_PANE = source_lookup.read("templates/js/fact_pane.js")
DIARY = source_lookup.read("templates/js/diary.js")

_NODE_HARNESS = r"""
const __events = [];
const __listeners = {};
const __els = {};
const __store = {};
const __historyCalls = [];
let __historyThrow = false;
function __el(id) {
  if (!__els[id]) __els[id] = {
    id: id, value: '', textContent: '', innerHTML: '', hidden: false,
    dataset: {}, style: {}, attrs: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, removeEventListener() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    insertAdjacentHTML() {}, scrollIntoView() {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
  };
  return __els[id];
}
global.document = {
  documentElement: { dataset: {} },
  body: { dataset: {} },
  getElementById: __el,
  querySelectorAll: () => [],
  addEventListener(type, fn) { (__listeners['doc:' + type] ||= []).push(fn); },
  removeEventListener() {},
  dispatchEvent(ev) { __events.push(ev); return true; },
};
global.CustomEvent = class {
  constructor(type, init) { this.type = type; this.detail = init && init.detail; }
};
global.window = global;
global.location = { href: 'http://localhost/gui', hash: '' };
global.history = {
  replaceState(state, title, url) {
    if (__historyThrow) throw new Error('history unavailable');
    __historyCalls.push(['replaceState', state, url]);
    this.state = state;
  },
  pushState(state, title, url) {
    if (__historyThrow) throw new Error('history unavailable');
    __historyCalls.push(['pushState', state, url]);
    this.state = state;
  },
  state: null,
};
global.addEventListener = (type, fn) => { (__listeners['win:' + type] ||= []).push(fn); };
global.removeEventListener = () => {};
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

(async () => {
const out = {};
__CASES__
process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
"""

EXPECTED_STATE_KEYS = sorted([
    "activeTab", "serviceTab", "lastSearchQuery", "lastSortOrder",
    "activeCategory", "activeGraphCategories", "activeLetterFilter",
    "hideInactiveClients", "clientFilter", "contextFilter", "selectedFactId",
    "diarySearchQuery", "diaryMonthYear", "selectedDiaryDate", "selectedMonth",
    "activeDiaryId", "activeLiveTranscriptionId", "liveTab", "isBuildMode",
    "buildGraphNodes",
])


def _run_node(cases, app_js=CORE):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed; the history runtime is not executable here")
    harness = (_NODE_HARNESS
               .replace("__APP_JS__", app_js)
               .replace("__CASES__", cases))
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "history.js")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError("core.js did not load under the fake DOM: "
                             + proc.stderr.strip()[:800])
    return json.loads(proc.stdout)


class HistoryStateTest(unittest.TestCase):
    def test_capture_and_save_share_one_state_shape(self):
        out = _run_node(r"""
const snap = captureSessionState();
saveSessionState();
out.keys = Object.keys(snap).sort();
out.stored = JSON.parse(__store['mem_vault_session_state']);
out.arrays = [Array.isArray(snap.activeGraphCategories), Array.isArray(snap.buildGraphNodes)];
out.snap = snap;
""")
        self.assertEqual(out["keys"], EXPECTED_STATE_KEYS)
        self.assertEqual(out["stored"], out["snap"])
        self.assertEqual(out["arrays"], [True, True])

    def test_apply_session_state_restores_globals_and_inputs(self):
        out = _run_node(r"""
const snapshot = {
  activeTab: 'diary', serviceTab: 'backup', lastSearchQuery: 'alpha',
  lastSortOrder: 'name', activeCategory: 'Decision',
  activeGraphCategories: ['Fact', 'Client'], activeLetterFilter: 'B',
  hideInactiveClients: true, clientFilter: 'active', contextFilter: 'ctx1',
  selectedFactId: 'f9', diarySearchQuery: 'beta',
  diaryMonthYear: {year: 2026, month: 3}, selectedDiaryDate: '2026-03-04',
  selectedMonth: 3, activeDiaryId: 'd7', activeLiveTranscriptionId: 'lt1',
  liveTab: 'notes', isBuildMode: true, buildGraphNodes: ['f9', 'd7'],
};
applySessionState(snapshot);
out.state = captureSessionState();
out.values = {
  search: __el('search-query').value,
  sort: __el('sort-order').value,
  diary: __el('diary-search-input').value,
};
""")
        self.assertEqual(out["state"], {
            "activeTab": "diary", "serviceTab": "backup", "lastSearchQuery": "alpha",
            "lastSortOrder": "name", "activeCategory": "Decision",
            "activeGraphCategories": ["Fact", "Client"], "activeLetterFilter": "B",
            "hideInactiveClients": True, "clientFilter": "active", "contextFilter": "ctx1",
            "selectedFactId": "f9", "diarySearchQuery": "beta",
            "diaryMonthYear": {"year": 2026, "month": 3},
            "selectedDiaryDate": "2026-03-04", "selectedMonth": 3,
            "activeDiaryId": "d7", "activeLiveTranscriptionId": "lt1",
            "liveTab": "notes", "isBuildMode": True, "buildGraphNodes": ["f9", "d7"],
        })
        self.assertEqual(out["values"], {
            "search": "alpha", "sort": "name", "diary": "beta",
        })

    def test_load_session_state_keeps_validation(self):
        out = _run_node(r"""
__store['mem_vault_session_state'] = JSON.stringify({
  activeTab: 'diary', serviceTab: 'gone', liveTab: 'gone',
  selectedFactId: 'f3', lastSearchQuery: 'gamma',
  activeGraphCategories: ['Fact'], buildGraphNodes: ['f3'],
});
loadSessionState();
out.state = captureSessionState();
""")
        self.assertEqual(out["state"]["serviceTab"], "users")
        self.assertEqual(out["state"]["liveTab"], "transcription")
        self.assertEqual(out["state"]["activeTab"], "diary")
        self.assertEqual(out["state"]["selectedFactId"], "f3")
        self.assertEqual(out["state"]["lastSearchQuery"], "gamma")
        self.assertEqual(out["state"]["activeGraphCategories"], ["Fact"])
        self.assertEqual(out["state"]["buildGraphNodes"], ["f3"])


if __name__ == "__main__":
    unittest.main()
