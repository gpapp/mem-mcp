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
    "selectedClientId", "selectedContextId",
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
  selectedFactId: 'f9', selectedClientId: 'c1', selectedContextId: 'ctx1',
  diarySearchQuery: 'beta',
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
            "selectedFactId": "f9", "selectedClientId": "c1",
            "selectedContextId": "ctx1", "diarySearchQuery": "beta",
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


class HistoryPushTest(unittest.TestCase):
    def test_parse_nav_hash_accepts_only_record_hashes(self):
        out = _run_node(r"""
out.accepted = ['#record/fact/abc', '#record/diary/d1', '#record/fact/a%20b'].map(parseNavHash);
out.rejected = ['#setup-connect', '', '#record/other/x', '#',
                '#record/fact/', '#record/fact/a/b', '#record/diary'].map(parseNavHash);
out.encoded = recordHash('fact', 'a b/c');
""")
        self.assertEqual(out["accepted"], [
            {"kind": "fact", "id": "abc"},
            {"kind": "diary", "id": "d1"},
            {"kind": "fact", "id": "a b"},
        ])
        self.assertEqual(out["rejected"], [None] * 7)
        self.assertEqual(out["encoded"], "#record/fact/a%20b%2Fc")

    def test_parse_nav_hash_accepts_tab_and_selection_hashes(self):
        out = _run_node(r"""
out.parsed = [
  '#client/c1', '#context/ctx1', '#live/lt1', '#live/lt1/notes',
  '#tab/diary', '#tab/clients', '#tab/service/backup', '#tab/live/notes',
  '#client/a%20b'
].map(parseNavHash);
out.rejected = [
  '#tab/unknown', '#tab/service', '#tab/service/gone', '#tab/live/gone',
  '#live/lt1/gone', '#client/', '#context/', '#tab/memories/extra'
].map(parseNavHash);
""")
        self.assertEqual(out["parsed"], [
            {"kind": "client", "id": "c1"},
            {"kind": "context", "id": "ctx1"},
            {"kind": "live", "id": "lt1", "tab": "transcription"},
            {"kind": "live", "id": "lt1", "tab": "notes"},
            {"kind": "tab", "tab": "diary", "sub": None},
            {"kind": "tab", "tab": "clients", "sub": None},
            {"kind": "tab", "tab": "service", "sub": "backup"},
            {"kind": "tab", "tab": "live", "sub": "notes"},
            {"kind": "client", "id": "a b"},
        ])
        self.assertEqual(out["rejected"], [None] * 8)

    def test_canonical_view_hash_covers_tabs_and_selections(self):
        out = _run_node(r"""
const base = captureSessionState();
const h = (patch) => _canonicalViewHash(Object.assign({}, base, patch));
out.hashes = {
  memories: h({activeTab: 'memories', selectedFactId: null}),
  fact: h({activeTab: 'memories', selectedFactId: 'f a'}),
  diary: h({activeTab: 'diary', activeDiaryId: 'd1'}),
  diaryTab: h({activeTab: 'diary', activeDiaryId: null}),
  clients: h({activeTab: 'clients', selectedClientId: null, selectedContextId: null}),
  client: h({activeTab: 'clients', selectedClientId: 'c1', selectedContextId: null}),
  context: h({activeTab: 'clients', selectedClientId: 'c1', selectedContextId: 'ctx1'}),
  liveTab: h({activeTab: 'live', liveTab: 'notes', activeLiveTranscriptionId: null}),
  live: h({activeTab: 'live', liveTab: 'transcription', activeLiveTranscriptionId: 'lt1'}),
  liveNotes: h({activeTab: 'live', liveTab: 'notes', activeLiveTranscriptionId: 'lt1'}),
  service: h({activeTab: 'service', serviceTab: 'backup'}),
  graph: h({activeTab: 'graph'}),
};
""")
        self.assertEqual(out["hashes"], {
            "memories": "#tab/memories",
            "fact": "#record/fact/f%20a",
            "diary": "#record/diary/d1",
            "diaryTab": "#tab/diary",
            "clients": "#tab/clients",
            "client": "#client/c1",
            "context": "#context/ctx1",
            "liveTab": "#tab/live/notes",
            "live": "#live/lt1",
            "liveNotes": "#live/lt1/notes",
            "service": "#tab/service/backup",
            "graph": "#tab/graph",
        })

    def test_seed_replaces_initial_entry_without_changing_url(self):
        out = _run_node(r"""
const before = location.href;
seedHistoryState();
out.calls = __historyCalls;
out.href = location.href;
out.before = before;
""")
        self.assertEqual(len(out["calls"]), 1)
        self.assertEqual(out["calls"][0][0], "replaceState")
        self.assertEqual(out["calls"][0][2], "http://localhost/gui")
        self.assertEqual(out["calls"][0][1]["activeTab"], "memories")
        self.assertEqual(out["href"], out["before"])

    def test_link_badge_click_pushes_fact_and_diary_entries(self):
        out = _run_node(r"""
_jumpCalls = []; _selectCalls = []; _tabCalls = [];
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
jumpToMemory = (id) => { _jumpCalls.push(id); selectedFactId = id; };
selectDiaryEntry = (id) => { _selectCalls.push(id); activeDiaryId = id; };
switchTab = (tab) => { _tabCalls.push(tab); activeTab = tab; };
const factEvent = { target: { closest: (sel) =>
  sel === '.link-content[data-nav-kind][data-nav-id]'
    ? { dataset: { navKind: 'fact', navId: 'f2' } } : null } };
await handleNavClick(factEvent);
const diaryEvent = { target: { closest: (sel) =>
  sel === '.link-content[data-nav-kind][data-nav-id]'
    ? { dataset: { navKind: 'diary', navId: 'd2' } } : null } };
await handleNavClick(diaryEvent);
out.jumps = _jumpCalls;
out.selects = _selectCalls;
out.tabs = _tabCalls;
out.calls = __historyCalls;
""")
        self.assertEqual(out["jumps"], ["f2"])
        self.assertEqual(out["selects"], ["d2"])
        self.assertEqual(out["tabs"], ["diary"])
        self.assertEqual([c[0] for c in out["calls"]], ["pushState", "pushState"])
        self.assertEqual(out["calls"][0][2], "#record/fact/f2")
        self.assertEqual(out["calls"][0][1]["selectedFactId"], "f2")
        self.assertEqual(out["calls"][1][2], "#record/diary/d2")
        self.assertEqual(out["calls"][1][1]["activeTab"], "diary")
        self.assertEqual(out["calls"][1][1]["activeDiaryId"], "d2")

    def test_setup_anchor_hashes_are_ignored(self):
        out = _run_node(r"""
_jumpCalls = []; _selectCalls = [];
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
jumpToMemory = (id) => _jumpCalls.push(id);
selectDiaryEntry = (id) => _selectCalls.push(id);
out.parsed = parseNavHash('#setup-connect');
await handleNavClick({ target: { closest: () => null } });
out.jumps = _jumpCalls;
out.selects = _selectCalls;
out.calls = __historyCalls;
""")
        self.assertIsNone(out["parsed"])
        self.assertEqual(out["jumps"], [])
        self.assertEqual(out["selects"], [])
        self.assertEqual(out["calls"], [])

    def test_history_api_failure_does_not_break_navigation(self):
        out = _run_node(r"""
__historyThrow = true;
_jumpCalls = [];
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
jumpToMemory = (id) => _jumpCalls.push(id);
seedHistoryState();
await handleNavClick({ target: { closest: () =>
  ({ dataset: { navKind: 'fact', navId: 'f2' } }) } });
out.jumps = _jumpCalls;
""")
        self.assertEqual(out["jumps"], ["f2"])

    def test_link_badges_are_the_only_data_nav_elements(self):
        link_section = FACT_PANE[FACT_PANE.index("function renderLinkSection"):
                                 FACT_PANE.index("function _showFactMenu")]
        fact_spans = [line for line in link_section.splitlines()
                      if 'class="link-content"' in line]
        self.assertEqual(len(fact_spans), 2)
        self.assertIn('data-nav-kind="diary" data-nav-id="${l.target_id}"', fact_spans[0])
        self.assertIn('data-nav-kind="fact" data-nav-id="${l.target_id}"', fact_spans[1])
        self.assertTrue(all("onclick=" not in line for line in fact_spans))

        view_mode = DIARY[DIARY.index("function renderDiaryViewMode"):
                          DIARY.index("function _showScopePopup")]
        diary_spans = [line for line in view_mode.splitlines()
                       if 'class="link-content"' in line]
        self.assertEqual(len(diary_spans), 1)
        self.assertIn('data-nav-kind="fact" data-nav-id="${m.id}"', diary_spans[0])
        self.assertNotIn("onclick=", diary_spans[0])

        cancel_edit = FACT_PANE[FACT_PANE.index("function cancelLinkEdit"):
                                 FACT_PANE.index("let _jumpSelectTimer")]
        self.assertIn('class="link-content"', cancel_edit)
        self.assertIn("selectFact('${badgeTarget}')", cancel_edit)
        self.assertNotIn("data-nav-kind", cancel_edit)

        self.assertEqual(FACT_PANE.count("data-nav-kind"), 2)
        self.assertEqual(DIARY.count("data-nav-kind"), 1)
        self.assertIn(".link-content[data-nav-kind][data-nav-id]", CORE)
        self.assertNotIn("data-nav-kind=\"", CORE)
        self.assertIn("document.addEventListener('click', handleNavClick)", CORE)

    def test_tab_switches_and_repeated_selections_push_once_per_view(self):
        out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
loadGraph = async () => {};
loadClients = async () => {};
loadLiveLanguages = async () => {};
loadLive = async () => {};
loadPSKs = async () => {};
loadAsrToken = async () => {};
seedHistoryState();
__historyCalls.length = 0;
switchTab('diary');
switchTab('diary');
activeTab = 'memories'; selectedFactId = 'f1'; pushViewHistory();
selectedFactId = 'f2'; pushViewHistory();
selectedFactId = 'f2'; pushViewHistory();
out.urls = __historyCalls.map(c => [c[0], c[2]]);
""")
        self.assertEqual(out["urls"], [
            ["pushState", "#tab/diary"],
            ["pushState", "#record/fact/f1"],
            ["pushState", "#record/fact/f2"],
        ])

    def test_composite_navigation_is_muted_then_pushes_once(self):
        out = _run_node(r"""
seedHistoryState();
__historyCalls.length = 0;
_muteHistory(() => {
  activeTab = 'diary';
  activeDiaryId = 'd9';
  pushViewHistory();
});
pushViewHistory();
out.calls = __historyCalls;
""")
        self.assertEqual([c[2] for c in out["calls"]], ["#record/diary/d9"])
        self.assertEqual(out["calls"][0][1]["activeDiaryId"], "d9")

    def test_selection_and_tab_call_sites_push_and_loads_do_not(self):
        fact_pane = source_lookup.read("templates/js/fact_pane.js")
        diary = source_lookup.read("templates/js/diary.js")
        clients = source_lookup.read("templates/js/clients.js")
        live = source_lookup.read("templates/js/live.js")
        service = source_lookup.read("templates/js/service_admin.js")
        core = CORE
        self.assertIn("pushViewHistory()", fact_pane[fact_pane.index("function selectFact"):fact_pane.index("function clearFactPane")])
        self.assertIn("pushViewHistory()", diary[diary.index("function selectDiaryEntry"):diary.index("function clearDiaryView")])
        self.assertIn("pushViewHistory()", clients[clients.index("function selectClient"):clients.index("function clientBack")])
        for name, next_name in (("selectContext", "selectClient"),
                                ("selectClient", "clientBack")):
            body = clients[clients.index(f"function {name}("):
                           clients.index(f"function {next_name}(")]
            self.assertIn("saveSessionState();", body)
            self.assertIn("pushViewHistory();", body)
        self.assertIn("pushViewHistory()", live[live.index("async function openLiveTranscription"):live.index("function renderLiveWorkspace")])
        self.assertIn("pushViewHistory()", live[live.index("function switchLiveTab"):live.index("// Live transcription key")])
        self.assertIn("pushViewHistory()", service[service.index("function switchServiceTab"):service.index("function switchServiceTab") + 1200])
        self.assertIn("pushViewHistory()", core[core.index("function switchTab"):core.index("function showFactInMemories")])
        self.assertIn("selectFact(selectedFactId, {history:false})", fact_pane)
        self.assertIn("selectDiaryEntry(activeDiaryId, {history:false})", diary)
        self.assertIn("selectDiaryEntry(diaryEntries[0].id, {history:false})", diary)
        self.assertIn("pushViewHistory()", core[core.index("function handleNavClick"):core.index("let _historyRestoreToken")])


class HistoryRestoreTest(unittest.TestCase):
    def test_popstate_restores_tab_selection_and_cleared_filters(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = { tab: [], render: [], fact: [], clear: [], diary: [] };
switchTab = (t) => { _calls.tab.push(t); activeTab = t; };
renderMemories = () => _calls.render.push(true);
selectFact = (id) => { _calls.fact.push(id); selectedFactId = id; };
clearFactPane = () => { _calls.clear.push(true); selectedFactId = null; };
selectDiaryEntry = (id) => _calls.diary.push(id);
initRecordHistory();
const first = Object.assign(captureSessionState(), {
  activeTab: 'memories', selectedFactId: 'f1', lastSearchQuery: 'alpha',
  activeCategory: 'Decision', lastSortOrder: 'name'
});
const second = Object.assign(captureSessionState(), {
  activeTab: 'memories', selectedFactId: 'f2', lastSearchQuery: '',
  activeCategory: null, lastSortOrder: 'date'
});
applySessionState(second);
__listeners['win:popstate'].forEach(fn => fn({ state: first }));
await new Promise(r => setTimeout(r, 0));
out.state = captureSessionState();
out.values = {
  search: __el('search-query').value,
  sort: __el('sort-order').value,
  diary: __el('diary-search-input').value,
};
out.calls = _calls;
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["state"]["activeTab"], "memories")
        self.assertEqual(out["state"]["selectedFactId"], "f1")
        self.assertEqual(out["state"]["lastSearchQuery"], "alpha")
        self.assertEqual(out["state"]["activeCategory"], "Decision")
        self.assertEqual(out["state"]["lastSortOrder"], "name")
        self.assertEqual(out["values"], {"search": "alpha", "sort": "name", "diary": ""})
        self.assertEqual(out["calls"], {
            "tab": ["memories"], "render": [True], "fact": ["f1"],
            "clear": [], "diary": [],
        })
        self.assertEqual(out["historyCalls"], [])

    def test_forward_restores_diary_entry(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = { tab: [], diary: [], fact: [] };
switchTab = (t) => { _calls.tab.push(t); activeTab = t; };
selectDiaryEntry = (id) => { _calls.diary.push(id); activeDiaryId = id; };
selectFact = (id) => _calls.fact.push(id);
initRecordHistory();
const snapshot = Object.assign(captureSessionState(), {
  activeTab: 'diary', activeDiaryId: 'd1', diarySearchQuery: 'standup'
});
__listeners['win:popstate'].forEach(fn => fn({ state: snapshot }));
await new Promise(r => setTimeout(r, 0));
out.calls = _calls;
out.activeDiaryId = activeDiaryId;
out.diaryQuery = __el('diary-search-input').value;
""")
        self.assertEqual(out["calls"], {"tab": ["diary"], "diary": ["d1"], "fact": []})
        self.assertEqual(out["activeDiaryId"], "d1")
        self.assertEqual(out["diaryQuery"], "standup")

    def test_deep_link_wins_over_localstorage_on_load(self):
        out = _run_node(r"""
__store['mem_vault_session_state'] = JSON.stringify({
  activeTab: 'memories', selectedFactId: 'f1'
});
location.hash = '#record/diary/d2';
location.href = 'http://localhost/gui#record/diary/d2';
loadSessionState();
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = { tab: [], diary: [], fact: [] };
switchTab = (t) => { _calls.tab.push(t); activeTab = t; };
selectDiaryEntry = (id) => { _calls.diary.push(id); activeDiaryId = id; };
selectFact = (id) => _calls.fact.push(id);
seedHistoryState();
initRecordHistory();
await new Promise(r => setTimeout(r, 0));
out.calls = _calls;
out.activeDiaryId = activeDiaryId;
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["calls"], {"tab": ["diary"], "diary": ["d2"], "fact": []})
        self.assertEqual(out["activeDiaryId"], "d2")
        self.assertEqual([c[0] for c in out["historyCalls"]],
                         ["replaceState", "replaceState"])
        self.assertEqual(out["historyCalls"][1][2], "http://localhost/gui#record/diary/d2")
        self.assertEqual(out["historyCalls"][1][1]["activeDiaryId"], "d2")

    def test_a_deep_link_to_an_unknown_record_stays_in_the_dashboard(self):
        out = _run_node(r"""
location.hash = '#record/fact/deleted-id';
location.href = 'http://localhost/gui#record/fact/deleted-id';
memories = [];
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_cleared = 0;
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = (id) => { if (!memories.find(m => m.id === id)) clearFactPane(); };
clearFactPane = () => { _cleared++; selectedFactId = null; };
seedHistoryState();
initRecordHistory();
await new Promise(r => setTimeout(r, 0));
out.cleared = _cleared;
out.selectedFactId = selectedFactId;
out.href = location.href;
""")
        self.assertEqual(out["cleared"], 1)
        self.assertIsNone(out["selectedFactId"])
        self.assertTrue(out["href"].startswith("http://localhost/gui"))

    def test_rapid_restores_ignore_stale_generations(self):
        out = _run_node(r"""
let resolveBoot;
_bootMemories = new Promise(r => { resolveBoot = r; });
_bootDiary = Promise.resolve();
_calls = { tab: [], fact: [], diary: [] };
switchTab = (t) => { _calls.tab.push(t); activeTab = t; };
renderMemories = () => {};
selectFact = (id) => { _calls.fact.push(id); selectedFactId = id; };
clearFactPane = () => {};
selectDiaryEntry = (id) => { _calls.diary.push(id); activeDiaryId = id; };
initRecordHistory();
const snapA = Object.assign(captureSessionState(), {
  activeTab: 'memories', selectedFactId: 'f1'
});
const snapB = Object.assign(captureSessionState(), {
  activeTab: 'diary', activeDiaryId: 'd2'
});
const pA = restoreHistoryState(snapA);
const pB = restoreHistoryState(snapB);
resolveBoot();
await Promise.all([pA, pB]);
out.calls = _calls;
out.activeTab = activeTab;
out.activeDiaryId = activeDiaryId;
out.selectedFactId = selectedFactId;
""")
        self.assertEqual(out["calls"], {"tab": ["diary"], "fact": [], "diary": ["d2"]})
        self.assertEqual(out["activeTab"], "diary")
        self.assertEqual(out["activeDiaryId"], "d2")
        self.assertIsNone(out["selectedFactId"])

    def test_hashchange_ignores_setup_anchors(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_restores = 0;
const _origApply = applySessionState;
applySessionState = (s) => { _restores++; return _origApply(s); };
switchTab = () => {};
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
location.hash = '#setup-connect';
initRecordHistory();
__listeners['win:hashchange'].forEach(fn => fn());
await new Promise(r => setTimeout(r, 0));
out.restores = _restores;
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["restores"], 0)
        self.assertEqual(out["historyCalls"], [])

    def test_restore_repaints_filter_controls(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = [];
for (const fn of ['renderCategorySidebar', 'renderAlphabetFilter',
                  'renderGraphCategorySidebar', 'renderClientFilterSelect',
                  '_applyDiaryPanelState']) {
  globalThis[fn] = () => _calls.push(fn);
}
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
initRecordHistory();
const snap = Object.assign(captureSessionState(), {
  activeCategory: 'Decision', activeLetterFilter: 'B',
  clientFilter: 'c1', diarySearchQuery: 'review'
});
__listeners['win:popstate'].forEach(fn => fn({ state: snap }));
await new Promise(r => setTimeout(r, 0));
out.calls = _calls;
""")
        self.assertEqual(out["calls"], [
            'renderCategorySidebar', 'renderAlphabetFilter',
            'renderGraphCategorySidebar', 'renderClientFilterSelect',
            '_applyDiaryPanelState',
        ])

    def test_restore_and_new_navigation_cancel_pending_jump(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_cancelled = 0;
_jumpCalls = [];
cancelPendingJump = () => { _cancelled++; };
jumpToMemory = (id) => _jumpCalls.push(id);
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
initRecordHistory();
__listeners['win:popstate'].forEach(fn => fn({ state: captureSessionState() }));
await new Promise(r => setTimeout(r, 0));
await handleNavClick({ target: { closest: () =>
  ({ dataset: { navKind: 'fact', navId: 'f2' } }) } });
out.cancelled = _cancelled;
out.jumps = _jumpCalls;
""")
        self.assertEqual(out["cancelled"], 2)
        self.assertEqual(out["jumps"], ["f2"])

    def test_jump_to_memory_timer_is_cancellable(self):
        self.assertIn("let _jumpSelectTimer = null;", FACT_PANE)
        self.assertIn("function cancelPendingJump()", FACT_PANE)
        self.assertIn("clearTimeout(_jumpSelectTimer)", FACT_PANE)
        self.assertIn("_jumpSelectTimer = setTimeout(() => {", FACT_PANE)
        self.assertIn("selectFact(targetId, {history:false});", FACT_PANE)
        self.assertIn("if (typeof cancelPendingJump === 'function') cancelPendingJump();", CORE)

    def test_diary_date_jump_timer_is_cancellable(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = { selected: [] };
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
renderDiaryMonthPager = () => {};
renderDiarySidebar = () => {};
selectDiaryEntry = (id) => { _calls.selected.push(id); };
jumpToMemory = () => {};
diaryEntries = [{ id: 'd1', date: '2026-12-20' }];
initRecordHistory();
goToDiaryDate('2026-12-20');
const snap = Object.assign(captureSessionState(), {
  activeTab: 'memories', selectedDiaryDate: null, diaryMonthYear: null
});
__listeners['win:popstate'].forEach(fn => fn({ state: snap }));
await new Promise(r => setTimeout(r, 200));
out.afterPopstate = captureSessionState();
out.callsAfterPopstate = _calls;
goToDiaryDate('2026-12-20');
await handleNavClick({ target: { closest: () =>
  ({ dataset: { navKind: 'fact', navId: 'f2' } }) } });
await new Promise(r => setTimeout(r, 200));
out.afterNavClick = captureSessionState();
out.callsAfterNavClick = _calls;
""")
        self.assertIsNone(out["afterPopstate"]["selectedDiaryDate"])
        self.assertIsNone(out["afterPopstate"]["diaryMonthYear"])
        self.assertEqual(out["callsAfterPopstate"]["selected"], [])
        self.assertIsNone(out["afterNavClick"]["selectedDiaryDate"])
        self.assertIsNone(out["afterNavClick"]["diaryMonthYear"])
        self.assertEqual(out["afterNavClick"]["selectedFactId"], "f2")
        self.assertEqual(out["callsAfterNavClick"]["selected"], [])
        self.assertIn("let _diaryDateTimer = null;", CORE)
        self.assertIn("function cancelPendingDiaryDate()", CORE)
        self.assertIn("_diaryDateTimer = setTimeout(() => {", CORE)
        handle_nav = CORE[CORE.index("async function handleNavClick"):
                          CORE.index("let _historyRestoreToken")]
        self.assertIn("cancelPendingDiaryDate();", handle_nav)
        restore = CORE[CORE.index("async function restoreHistoryState"):
                        CORE.index("function _replaceResolvedHistoryState")]
        self.assertIn("cancelPendingDiaryDate();", restore)

    def test_superseded_hashchange_restores_do_not_replace_history_state(self):
        out = _run_node(r"""
let resolveBoot;
_bootMemories = new Promise(r => { resolveBoot = r; });
_bootDiary = Promise.resolve();
_tabs = [];
switchTab = (t) => { _tabs.push(t); activeTab = t; };
renderMemories = () => {};
selectFact = (id) => { selectedFactId = id; };
clearFactPane = () => {};
selectDiaryEntry = (id) => { activeDiaryId = id; };
initRecordHistory();
location.hash = '#record/fact/f1';
__listeners['win:hashchange'].forEach(fn => fn());
location.hash = '#record/diary/d2';
__listeners['win:hashchange'].forEach(fn => fn());
resolveBoot();
await new Promise(r => setTimeout(r, 10));
out.tabs = _tabs;
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["tabs"], ["diary"])
        self.assertEqual([c[0] for c in out["historyCalls"]], ["replaceState"])
        self.assertEqual(out["historyCalls"][0][1]["activeDiaryId"], "d2")

    def test_popstate_suppresses_companion_hashchange_then_accepts_next(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_tabs = [];
switchTab = (t) => { _tabs.push(t); activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
location.hash = '';
initRecordHistory();
location.hash = '#record/fact/f1';
const snap = Object.assign(captureSessionState(), {
  activeTab: 'memories', selectedFactId: 'f1'
});
__listeners['win:popstate'].forEach(fn => fn({ state: snap }));
__listeners['win:hashchange'].forEach(fn => fn());
await new Promise(r => setTimeout(r, 0));
out.tabsAfterSuppressed = _tabs.slice();
out.historyCalls = __historyCalls.slice();
location.hash = '#record/diary/d2';
__listeners['win:hashchange'].forEach(fn => fn());
await new Promise(r => setTimeout(r, 0));
out.tabsAfterGenuine = _tabs.slice();
""")
        self.assertEqual(out["tabsAfterSuppressed"], ["memories"])
        self.assertEqual(out["historyCalls"], [])
        self.assertEqual(out["tabsAfterGenuine"], ["memories", "diary"])

    def test_restoring_diary_without_selection_clears_detail_pane(self):
        out = _run_node(r"""
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_calls = { diary: [], clear: [] };
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = (id) => _calls.diary.push(id);
clearDiaryView = () => _calls.clear.push(true);
initRecordHistory();
const snap = Object.assign(captureSessionState(), {
  activeTab: 'diary', activeDiaryId: null, diarySearchQuery: 'standup'
});
__listeners['win:popstate'].forEach(fn => fn({ state: snap }));
await new Promise(r => setTimeout(r, 0));
out.calls = _calls;
out.activeDiaryId = activeDiaryId;
out.diaryQuery = __el('diary-search-input').value;
""")
        self.assertEqual(out["calls"], {"diary": [], "clear": [True]})
        self.assertIsNone(out["activeDiaryId"])
        self.assertEqual(out["diaryQuery"], "standup")
        self.assertIn("function clearDiaryView()", DIARY)

    def test_context_deep_link_restores_client_selection_after_load(self):
        out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
location.hash = '#context/ctx1';
location.href = 'http://localhost/gui#context/ctx1';
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
_order = [];
switchTab = (t) => { activeTab = t; _order.push('tab:' + t); };
loadClients = async () => { _order.push('loadClients'); };
selectContext = (ctx, cli) => { _order.push('context:' + ctx); selectedContextId = ctx; selectedClientId = cli || 'c1'; };
selectClient = (id) => { _order.push('client:' + id); selectedClientId = id; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
seedHistoryState();
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.order = _order;
out.state = captureSessionState();
out.urls = __historyCalls.map(c => c[0] + ':' + c[2]);
""")
        self.assertEqual(out["order"], ["tab:clients", "loadClients", "context:ctx1"])
        self.assertEqual(out["state"]["activeTab"], "clients")
        self.assertEqual(out["state"]["selectedContextId"], "ctx1")
        self.assertEqual(out["state"]["selectedClientId"], "c1")
        self.assertEqual(out["urls"][-1], "replaceState:http://localhost/gui#context/ctx1")

    def test_live_transcription_and_subtab_hashes_restore_muted(self):
        out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
loadLiveLanguages = async () => {};
loadLive = async () => {};
_calls = [];
switchTab = (t) => { activeTab = t; };
switchLiveTab = (tab, opts) => { _calls.push(['liveTab', tab, !!(opts && opts.silent)]); liveTab = tab; };
openLiveTranscription = async (id, opts) => { _calls.push(['open', id, !!(opts && opts.background)]); activeLiveTranscriptionId = id; };
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
location.hash = '#live/lt1/notes';
location.href = 'http://localhost/gui#live/lt1/notes';
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.calls = _calls;
out.state = captureSessionState();
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["state"]["activeTab"], "live")
        self.assertEqual(out["state"]["activeLiveTranscriptionId"], "lt1")
        self.assertEqual(out["state"]["liveTab"], "notes")
        self.assertIn(["liveTab", "notes", True], out["calls"])
        self.assertIn(["open", "lt1", True], out["calls"])
        self.assertEqual([c[0] for c in out["historyCalls"]], ["replaceState"])

    def test_service_subtab_hash_restores_without_push(self):
        out = _run_node(r"""
loadMemories = async () => {};
loadDiary = async () => {};
_calls = [];
switchServiceTab = (tab) => { _calls.push(tab); serviceTab = tab; };
switchTab = (t) => { activeTab = t; if (t === 'service') switchServiceTab(serviceTab); };
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
location.hash = '#tab/service/backup';
location.href = 'http://localhost/gui#tab/service/backup';
initRecordHistory();
await new Promise(r => setTimeout(r, 10));
out.calls = _calls;
out.state = captureSessionState();
out.historyCalls = __historyCalls;
""")
        self.assertEqual(out["calls"], ["backup"])
        self.assertEqual(out["state"]["activeTab"], "service")
        self.assertEqual(out["state"]["serviceTab"], "backup")
        self.assertEqual([c[0] for c in out["historyCalls"]], ["replaceState"])

    def test_unrelated_navigation_during_boot_restore_await_is_not_suppressed(self):
        out = _run_node(r"""
let resolveBoot;
_bootMemories = new Promise(r => { resolveBoot = r; });
_bootDiary = Promise.resolve();
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = (id) => { selectedFactId = id; };
clearFactPane = () => {};
selectDiaryEntry = () => {};
seedHistoryState();
__historyCalls.length = 0;
location.hash = '#record/fact/f1';
location.href = 'http://localhost/gui#record/fact/f1';
initRecordHistory();
activeTab = 'diary';
pushViewHistory();
out.duringBoot = __historyCalls.map(c => c[0] + ':' + c[2]);
out.userState = Object.assign({}, history.state);
resolveBoot();
await new Promise(r => setTimeout(r, 10));
out.historyCalls = __historyCalls.map(c => c[0] + ':' + c[2]);
out.state = captureSessionState();
out.historyState = history.state;
""")
        self.assertEqual(out["duringBoot"], ["pushState:#tab/diary"])
        self.assertEqual(out["historyCalls"], ["pushState:#tab/diary"])
        self.assertEqual(out["state"]["activeTab"], "diary")
        self.assertIsNone(out["state"]["selectedFactId"])
        self.assertEqual(out["historyState"], out["userState"])
        self.assertEqual(out["historyState"]["activeTab"], "diary")

    def test_unrelated_navigation_during_client_load_await_is_not_suppressed(self):
        out = _run_node(r"""
let resolveClients;
loadMemories = async () => {};
loadDiary = async () => {};
loadClients = () => new Promise(r => { resolveClients = r; });
switchTab = (t) => { activeTab = t; };
renderMemories = () => {};
selectFact = () => {};
clearFactPane = () => {};
selectDiaryEntry = () => {};
_contextCalls = 0;
selectContext = (ctx, cli) => {
  _contextCalls++;
  selectedContextId = ctx;
  selectedClientId = cli || 'c1';
  pushViewHistory();
};
_bootMemories = Promise.resolve();
_bootDiary = Promise.resolve();
seedHistoryState();
__historyCalls.length = 0;
location.hash = '#context/ctx1';
location.href = 'http://localhost/gui#context/ctx1';
initRecordHistory();
await new Promise(r => setTimeout(r, 0));
activeTab = 'diary';
pushViewHistory();
out.duringLoad = __historyCalls.map(c => c[0] + ':' + c[2]);
out.userState = Object.assign({}, history.state);
resolveClients();
await new Promise(r => setTimeout(r, 10));
out.historyCalls = __historyCalls.map(c => c[0] + ':' + c[2]);
out.state = captureSessionState();
out.historyState = history.state;
out.contextCalls = _contextCalls;
""")
        self.assertEqual(out["duringLoad"], ["pushState:#tab/diary"])
        self.assertEqual(out["historyCalls"], ["pushState:#tab/diary"])
        self.assertEqual(out["state"]["activeTab"], "diary")
        self.assertEqual(out["historyState"], out["userState"])
        self.assertEqual(out["historyState"]["activeTab"], "diary")
        self.assertEqual(out["contextCalls"], 0)


class NavDestinationStateTest(unittest.TestCase):
    def test_builds_every_parse_shape(self):
        out = _run_node(r"""
const base = {
  activeTab: 'memories',
  selectedFactId: 'f1', activeDiaryId: 'd1',
  selectedClientId: 'c1', selectedContextId: 'ctx1',
  serviceTab: 'audit', liveTab: 'notes',
  activeLiveTranscriptionId: 'lt1',
};
const stateFor = (dest) => {
  applySessionState(base);
  return _navDestinationState(dest);
};
out.fact = stateFor({kind: 'fact', id: 'f2'});
out.diary = stateFor({kind: 'diary', id: 'd2'});
out.client = stateFor({kind: 'client', id: 'c2'});
out.contextOther = stateFor({kind: 'context', id: 'ctx2'});
out.contextSame = stateFor({kind: 'context', id: 'ctx1'});
out.liveDefault = stateFor({kind: 'live', id: 'lt2', tab: 'transcription'});
out.liveNotes = stateFor({kind: 'live', id: 'lt2', tab: 'notes'});
out.tabMemories = stateFor({kind: 'tab', tab: 'memories', sub: null});
out.tabDiary = stateFor({kind: 'tab', tab: 'diary', sub: null});
out.tabClients = stateFor({kind: 'tab', tab: 'clients', sub: null});
out.tabLive = stateFor({kind: 'tab', tab: 'live', sub: 'notes'});
out.tabService = stateFor({kind: 'tab', tab: 'service', sub: 'backup'});
out.tabGraph = stateFor({kind: 'tab', tab: 'graph', sub: null});
""")
        self.assertEqual(
            (out["fact"]["activeTab"], out["fact"]["selectedFactId"], out["fact"]["activeDiaryId"]),
            ("memories", "f2", None),
        )
        self.assertEqual(
            (out["diary"]["activeTab"], out["diary"]["activeDiaryId"], out["diary"]["selectedFactId"]),
            ("diary", "d2", None),
        )
        self.assertEqual(
            (out["client"]["activeTab"], out["client"]["selectedClientId"], out["client"]["selectedContextId"]),
            ("clients", "c2", None),
        )
        self.assertEqual(
            (out["contextOther"]["activeTab"], out["contextOther"]["selectedContextId"], out["contextOther"]["selectedClientId"]),
            ("clients", "ctx2", None),
        )
        self.assertEqual(
            (out["contextSame"]["selectedContextId"], out["contextSame"]["selectedClientId"]),
            ("ctx1", "c1"),
        )
        self.assertEqual(
            (out["liveDefault"]["activeTab"], out["liveDefault"]["activeLiveTranscriptionId"], out["liveDefault"]["liveTab"]),
            ("live", "lt2", "transcription"),
        )
        self.assertEqual(
            (out["liveNotes"]["activeLiveTranscriptionId"], out["liveNotes"]["liveTab"]),
            ("lt2", "notes"),
        )
        self.assertEqual(
            (out["tabMemories"]["activeTab"], out["tabMemories"]["selectedFactId"], out["tabMemories"]["activeDiaryId"]),
            ("memories", None, "d1"),
        )
        self.assertEqual(
            (out["tabDiary"]["activeTab"], out["tabDiary"]["activeDiaryId"], out["tabDiary"]["selectedFactId"]),
            ("diary", None, "f1"),
        )
        self.assertEqual(
            (out["tabClients"]["activeTab"], out["tabClients"]["selectedClientId"], out["tabClients"]["selectedContextId"]),
            ("clients", None, None),
        )
        self.assertEqual(
            (out["tabLive"]["activeTab"], out["tabLive"]["liveTab"], out["tabLive"]["activeLiveTranscriptionId"]),
            ("live", "notes", None),
        )
        self.assertEqual(
            (out["tabService"]["activeTab"], out["tabService"]["serviceTab"]),
            ("service", "backup"),
        )
        self.assertEqual(out["tabGraph"]["activeTab"], "graph")


if __name__ == "__main__":
    unittest.main()
