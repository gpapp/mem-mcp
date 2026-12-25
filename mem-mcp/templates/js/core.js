// core.js - owns the shared scope (api helpers, session state, the svg icon set icon/emptyState, the theme switch applyTheme/toggleTheme, the mobile drawer openSidebar/closeSidebar, toast, markdown editor, SSE init, switchTab, the cross-tab navigation helpers showFactInMemories/startFactEditById/goToDiaryDate, LiveCapture) and EVERY load-time statement in the original script order; expects nothing from other dashboard files because it loads first; the Jinja consts PSK_PREFIX/MCP_URL/SESSION_MAX_AGE_DAYS moved here from the Setup section, before their first reader.
// expects from core.js: nothing - core.js is the first script; later files expect its globals.
// load-time rule: only this file runs executable top-level statements; later files may declare state but nothing may read it at load time, and core's load-time code references only bindings it declares itself.

  // Enable GFM (task lists, tables, etc.) — marked v18 default renderer handles checkboxes
  marked.use({ gfm: true, breaks: true });

  // ---- Markdown editor: a toolbar + Write/Preview pair around a plain
  // textarea. The textarea stays the source of truth — every save path keeps
  // reading `.value` — and formatting goes through `setRangeText`, which
  // preserves the browser's native undo stack (a contenteditable rewrite of
  // the value would not). Preview renders through the same `marked` the
  // viewers use, so what preview shows is what the reader gets. The task
  // button exists because `## Actions` / `- [ ]` bullets are the format the
  // commitments register parses on save.
  function mdBarHtml(taId) {
    const b = (kind, label, title) =>
      `<button type="button" class="md-btn" title="${title}" onmousedown="event.preventDefault()" onclick="mdFormat('${taId}','${kind}')">${label}</button>`;
    return `<div class="md-toolbar" id="md-bar-${taId}">`
      + b('bold', '<strong>B</strong>', 'Bold (Ctrl+B)')
      + b('italic', '<em>I</em>', 'Italic (Ctrl+I)')
      + b('h2', 'H2', 'Heading')
      + b('ul', '• —', 'Bullet list')
      + b('ol', '1.', 'Numbered list')
      + b('task', '☑', 'Task checkbox — becomes an action item on save')
      + b('quote', '❝', 'Blockquote')
      + b('code', '&lt;/&gt;', 'Inline code')
      + b('link', '🔗', 'Link')
      + `<span class="md-tabs">`
      + `<button type="button" class="md-btn md-tab on" id="md-write-${taId}" onclick="mdShowWrite('${taId}')">Write</button>`
      + `<button type="button" class="md-btn md-tab" id="md-preview-tab-${taId}" onclick="mdTogglePreview('${taId}')">Preview</button>`
      + `</span></div>`;
  }
  function mdPreviewHtml(taId) {
    return `<div class="md-preview markdown-body" id="md-preview-${taId}"></div>`;
  }
  // Wire one textarea: live preview refresh and the two shortcuts the browser
  // has no native meaning for in a plain textarea. Guarded on mdWired so a
  // re-render cannot stack a second listener.
  function mdEditorWire(taId) {
    const ta = document.getElementById(taId);
    if (!ta || ta.dataset.mdWired) return;
    ta.dataset.mdWired = '1';
    ta.addEventListener('input', () => mdRefreshPreview(taId));
    ta.addEventListener('keydown', (e) => {
      if (!(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
      const k = (e.key || '').toLowerCase();
      if (k === 'b') { e.preventDefault(); mdFormat(taId, 'bold'); }
      else if (k === 'i') { e.preventDefault(); mdFormat(taId, 'italic'); }
    });
  }
  // For a textarea already in static markup (the new-diary form): the render
  // functions inline mdBarHtml/mdPreviewHtml into their own innerHTML instead.
  function mdEditorMount(taId) {
    const ta = document.getElementById(taId);
    if (!ta) return;
    ta.insertAdjacentHTML('beforebegin', mdBarHtml(taId));
    ta.insertAdjacentHTML('afterend', mdPreviewHtml(taId));
    mdEditorWire(taId);
  }
  // Wrap the selection in a marker pair, then select the wrapped text so
  // typing replaces it. An empty selection types the markers in.
  function mdWrap(taId, mark) {
    const ta = document.getElementById(taId);
    if (!ta) return;
    const s = ta.selectionStart, e = ta.selectionEnd;
    const sel = ta.value.slice(s, e);
    ta.setRangeText(mark + sel + mark, s, e, 'end');
    ta.setSelectionRange(s + mark.length, s + mark.length + sel.length);
    ta.focus();
    ta.dispatchEvent(new Event('input', {bubbles: true}));
  }
  function mdLink(taId) {
    const ta = document.getElementById(taId);
    if (!ta) return;
    const s = ta.selectionStart, e = ta.selectionEnd;
    const sel = ta.value.slice(s, e) || 'text';
    ta.setRangeText(`[${sel}](url)`, s, e, 'end');
    const u0 = s + sel.length + 3;           // inside the (url) placeholder
    ta.setSelectionRange(u0, u0 + 3);
    ta.focus();
    ta.dispatchEvent(new Event('input', {bubbles: true}));
  }
  // Prefix each selected line, replacing a marker that is already there —
  // a bullet clicked twice must not become `- - item`. `once` restricts the
  // prefix to the first line and toggles it: the heading/quote shape, where
  // `## Title` going in again should come back out as plain text.
  function mdPrefixLines(taId, prefix, once) {
    const ta = document.getElementById(taId);
    if (!ta) return;
    const s = ta.selectionStart, e = ta.selectionEnd, v = ta.value;
    const ls = v.lastIndexOf('\n', s - 1) + 1;
    let le = v.indexOf('\n', e); if (le === -1) le = v.length; else le += 1;
    const trailing = v.slice(ls, le).endsWith('\n');
    const lines = v.slice(ls, le).replace(/\n$/, '').split('\n');
    const out = lines.map((line, i) => {
      const bare = line.replace(/^(\s*)(?:#{1,6} |> |[-*] \[[ xX]\] |[-*] |\d+\. )+/, '$1');
      if (once) {
        if (i > 0) return bare;
        return line.startsWith(prefix) ? bare : prefix + bare;
      }
      return bare.trim() ? prefix + bare : bare;
    }).join('\n') + (trailing ? '\n' : '');
    ta.setRangeText(out, ls, le, 'end');
    ta.setSelectionRange(ls, ls + out.length);
    ta.focus();
    ta.dispatchEvent(new Event('input', {bubbles: true}));
  }
  function mdFormat(taId, kind) {
    if (kind === 'bold') return mdWrap(taId, '**');
    if (kind === 'italic') return mdWrap(taId, '*');
    if (kind === 'code') return mdWrap(taId, '`');
    if (kind === 'link') return mdLink(taId);
    if (kind === 'h2') return mdPrefixLines(taId, '## ', true);
    if (kind === 'quote') return mdPrefixLines(taId, '> ', false);
    if (kind === 'ul') return mdPrefixLines(taId, '- ', false);
    if (kind === 'ol') return mdPrefixLines(taId, '1. ', false);
    if (kind === 'task') return mdPrefixLines(taId, '- [ ] ', false);
  }
  // Preview is a read of the textarea's current value; Write restores it
  // untouched, so a preview that is closed without editing loses nothing.
  function mdTogglePreview(taId) {
    const ta = document.getElementById(taId);
    const pv = document.getElementById('md-preview-' + taId);
    if (!ta || !pv) return;
    const show = pv.style.display !== 'block';
    pv.style.display = show ? 'block' : 'none';
    ta.style.display = show ? 'none' : '';
    const w = document.getElementById('md-write-' + taId);
    const p = document.getElementById('md-preview-tab-' + taId);
    if (w) w.classList.toggle('on', !show);
    if (p) p.classList.toggle('on', show);
    if (show) pv.innerHTML = marked.parse(ta.value || '');
  }
  function mdShowWrite(taId) {
    const pv = document.getElementById('md-preview-' + taId);
    if (pv && pv.style.display === 'block') mdTogglePreview(taId);
  }
  function mdRefreshPreview(taId) {
    const pv = document.getElementById('md-preview-' + taId);
    if (!pv || pv.style.display !== 'block') return;
    const ta = document.getElementById(taId);
    pv.innerHTML = marked.parse((ta && ta.value) || '');
  }

  const apiBase = "{{BASE_URL}}/api";
  // Server-owned cap (gui.py MERGE_MAX_CLUSTER). Passed in rather than repeated
  // as a literal so the input's max, the check below and the server's 400
  // cannot drift apart -- they are the same number. Kept inside a string
  // literal because every other Jinja value in this script is; a bare Jinja
  // expression would not survive `node --check` on the extracted script.
  // Never write Jinja's doubled braces in a comment here, even to describe
  // them: Jinja parses those too, and an ellipsis inside is a syntax error
  // that takes the whole page down at render time.
  const MERGE_MAX_CLUSTER = Number("{{MERGE_MAX_CLUSTER}}");
  // `get` took a single argument, so every call that passed a params object
  // had it silently dropped -- including all four graph calls, which meant
  // /api/graph never received clientId/contextId and the server-side scope
  // filter never ran. The list-level post-filter below was the only thing
  // filtering the graph, and it cannot express the *absence* of a link.
  function apiUrl(url, params) {
    if (!params) return `${apiBase}/${url}`;
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v === null || v === undefined || v === '') continue;
      qs.append(k, v);
    }
    const s = qs.toString();
    return `${apiBase}/${url}${s ? '?' + s : ''}`;
  }
  // A rejected api call used to hand back the bare Response, so the only thing
  // a caller could read was `e.status`. The reason lives in the body, and the
  // body is consumed lazily, so every 409 and 503 arrived as a bare status and
  // the UI could only say "failed" -- a rename conflict and a reclassify lock
  // are different problems and the toast could not tell them apart. Parse the
  // body once and reject with an object that keeps `status` (nine call sites
  // branch on it) and adds `detail`.
  async function apiFail(r) {
    let detail = '';
    try {
      const body = await r.clone().json();
      if (body && body.detail) detail = String(body.detail);
    } catch (_) { /* not JSON, or no body -- the status is all we have */ }
    const err = new Error(detail || r.statusText || `HTTP ${r.status}`);
    err.status = r.status;
    err.detail = detail;
    return Promise.reject(err);
  }
  const api = {
    get:    (url, params) => fetch(apiUrl(url, params)).then(r => r.ok ? r.json() : apiFail(r)),
    post:   (url, body) => fetch(`${apiBase}/${url}`, {method:'POST',  headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(r => r.ok ? r.json() : apiFail(r)),
    put:    (url, body) => fetch(`${apiBase}/${url}`, {method:'PUT',   headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(r => r.ok ? r.json() : apiFail(r)),
    patch:  (url, body) => fetch(`${apiBase}/${url}`, {method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(r => r.ok ? r.json() : apiFail(r)),
    delete: (url, body) => fetch(`${apiBase}/${url}`, {method:'DELETE', headers:{'Content-Type':'application/json'}, body: body ? JSON.stringify(body) : undefined}).then(r => r.ok ? r.json() : apiFail(r)),
  };

  // Prefer the server's reason over a generic failure string. The server builds
  // these deliberately -- "Another maintenance operation is running" names the
  // remedy -- so replacing one with "failed" discards the only actionable text
  // in the exchange. Longer than the default 2.5s: a real message needs reading.
  function toastApiError(e, fallback) {
    const detail = (e && e.detail) || '';
    toast(detail ? '⚠️ ' + detail : ('⚠️ ' + (fallback || 'Request failed')),
          detail ? 7000 : 2500);
  }

  function logout() {
    if (!confirm('Logout?')) return;
    fetch(`${apiBase}/auth/logout`, {method:'POST'}).then(() => window.location.href = "{{BASE_URL}}/");
  }

  let memories = [], diaryEntries = [], activeDiaryId = null, selectedDiaryDate = null, selectedMonth = null, diaryMonthYear = null, diarySearchQuery = '';
  let graphLoaded = false;
  let activeGraphCategories = new Set();
  let activeCategory = null;
  let activeLetterFilter = null;
  let hideInactiveClients = false;  // kept for session-state back-compat (mapped to clientFilter)
  let clientFilter = 'all';  // 'all' | 'active' | 'unassigned' | <clientId>
  let contextFilter = null;  // null | <contextId> — only active when clientFilter is a clientId
  let clientActiveMap = {};
  let clientListCache = [];
  // Sharing is off by default (MEM_SHARING_ENABLED), and with it off every share
  // route answers 404. The 🔗 Share buttons are omitted rather than rendered
  // dead: an operator who has not enabled the feature should not see it at all.
  const SHARING_ENABLED = document.body.dataset.sharingEnabled === 'true';

  // Shared scope predicate used by renderMemories / renderCategorySidebar.
  function memPassesScope(m) {
    if (clientFilter === 'all') return true;
    if (clientFilter === 'unassigned') {
      // Only the primary link. A RELEVANT_TO client does not count: the item is
      // genuinely not filed under anyone, which is what the classifier failed to
      // place and what a reclassify is for.
      return !m.clientId;
    }
    if (clientFilter === 'active') {
      // Generic facts (no client) always pass; only known-inactive clients are hidden.
      return !m.clientId || clientActiveMap[m.clientId] !== false;
    }
    // Specific client selected — the gate is "is this record anywhere in the
    // selected scope", and there are three ways to be in it: filed under the
    // client, filed under the project, or RELEVANT_TO either of them.
    //
    // The guard this replaces read `!contextFilter && ...`, which looks like
    // "a related client only counts when no project is selected" and does the
    // opposite of what it looks like: with a project selected, a record whose
    // ONLY link to that project is a RELEVANT_TO edge — filed under the
    // owner's own unshared client, which is what the classifier writes before
    // it gives up on a primary — failed the client gate and never reached the
    // project gate two lines below. Selecting a project whose records are all
    // related-linked showed 0, and the only way to reach one of those facts
    // was to navigate to it from a diary entry, where no scope predicate runs.
    // That is also why the letter row went stale: it is rendered from the same
    // predicate.
    const rel = Array.isArray(m.relevantClients) ? m.relevantClients : [];
    const inScope = m.clientId === clientFilter
        || (!!contextFilter && m.contextId === contextFilter)
        || rel.some(rc => rc.id === clientFilter || rc.id === contextFilter);
    if (!inScope) return false;
    // A project was named, so the project axis decides: filed under it, or
    // related to it.
    if (contextFilter) {
      return m.contextId === contextFilter || rel.some(rc => rc.id === contextFilter);
    }
    return true;
  }
  let lastSortOrder = 'alphabetical';
  let lastSearchQuery = '';
  // Filter-panel twisties: null means "use the device default" (collapsed on
  // a phone, open on desktop), applied lazily by the panel's own script.
  let memoriesPanelOpen = null;
  let diaryPanelOpen = null;
  let activeTab = 'memories';
  // Which Service sub-tab is open. Persisted alongside activeTab for the same
  // reason: an admin who is mid-repair when the browser closes should come back
  // to the repair panel, not to Users. Backup, Maintenance and Audit were one
  // Data panel until they were split; a persisted 'data' from that build fails
  // this list and falls back to 'users'.
  const SERVICE_TABS = ['users', 'models', 'backup', 'maintenance', 'audit'];
  let serviceTab = 'users';
  // Live notes. `liveTab` and the selected transcription are persisted with
  // the rest of the view state for the same reason as serviceTab: a reload
  // should land back on the pane the user was reading, not reset to the rail.
  const LIVE_TABS = ['transcription', 'notes'];
  // Main tabs the browser history vocabulary can address. Kept next to the
  // sub-tab lists because parseNavHash validates against all three.
  const NAV_TABS = ['memories', 'diary', 'live', 'chat', 'graph', 'clients', 'setup', 'service'];
  // The server's stop cleanup is bounded (tail drain up to 20 s, reader wait
  // 6 s, writer/queue join 5 s). Keep both browser fallbacks longer than that:
  // the socket close lets the tail arrive live, and the stop-path gate waiter
  // still hears `live_gate_released` before refreshing to Paused.
  const LIVE_STOP_CLOSE_GRACE_MS = 40000;
  const LIVE_STOP_GATE_WAIT_MS = 40000;
  const LIVE_STOP_REFRESH_DELAY_MS = 1800;
  let liveTab = 'transcription';
  let activeLiveTranscriptionId = null;
  let liveSessions = [];
  let liveDetail = null;
  let liveJob = null;
  let liveTranscriptJob = null;
  let liveLoaded = false;
  let liveLanguagesLoaded = false;
  let liveLoadInFlight = null;
  let liveLoadedTranscriptionId = null;
  let livePollTimer = null;
  let livePollToken = 0;
  // The `/api/events` stream; live status arrives only as SSE messages.
  let sseSource = null;
  let liveRecording = false;
  let livePaused = false;
  // Bumped by every Start and every Stop. A Start that is still waiting on the
  // microphone or the socket is not a recording yet, and without this a Stop
  // pressed in that window is overwritten by the start that lands after it.
  let liveStartToken = 0;
  // True while the SERVER still holds the audio gate: from the moment a pause
  // or stop is asked for until it answers that nothing is being transcribed.
  // The local liveRecording/livePaused flags are a guess made a second early,
  // and acting on the guess is what made "Update now" answer 409 -- the pause
  // closes the stream on purpose and then waits for asr-mcp to finish the last
  // sentence, so the gate outlives the click that appears to have paused it.
  let liveGatePending = false;
  let liveBackgroundSummarize = false;
  // Resolvers waiting for `live_gate_released`. A push wakes them; the timeout
  // in waitForLiveGate is what keeps a dropped stream from wedging the panel.
  let liveGateWaiters = [];
  // The last `live_gate_released` seen, cleared when a pause, stop or start is
  // asked for. The server ends the gate and publishes the release **before**
  // the browser's own `stopped`/`paused` handler runs, so the event arrived
  // while no waiter existed: without remembering it, a stop would wait for a
  // push that had already been delivered.
  let liveGateReleased = null;
  let liveStopRefreshTimer = null;
  let liveStopRefreshToken = 0;
  // Only an explicit selection/open advances this generation. Automatic
  // background refreshes (loadLive, SSE/job resync, stop refresh) read it but
  // never advance it, so they cannot invalidate a newer pending selection.
  let liveSelectionToken = 0;
  let liveAutoOpenToken = 0;
  let livePendingSelection = null;
  let liveEditingSegmentId = null;
  let liveOffset = 0;
  let selectedFactId = null;
  let selectedClientId = null;
  let selectedContextId = null;
  let network = null;
  let graphResizeObserver = null;
  // Monotonic token so a stale /api/graph response cannot render over a newer
  // one. Two loads in flight (clicking two category chips) both cleared the
  // container, then both built a network into it.
  let graphLoadToken = 0;
  /* ── Lazy loading (infinite scroll): render in batches, append on scroll ── */
  const LAZY_BATCH = 50;
  let memVisible = [], memRendered = 0, memObserver = null;
  let diaryVisible = [], diaryRendered = 0, diaryObserver = null;
  let graphData = { nodes: null, edges: null };
  // node id -> raw type label ('Fact' | 'DiaryEntry' | 'Client' | ...), stashed
  // by loadGraph. The vis DataSet keeps only the display label, so this is how
  // the detail panel tells a record from a scope node without re-fetching.
  let graphRawLabelById = {};
  let isBuildMode = false;
  let buildGraphNodes = new Set();
  let buildGraphEdges = new Set();
  let currentContextNode = null;

  // One state shape for localStorage persistence and browser history entries.
  // Both paths restore through applySessionState so a new field cannot be saved
  // by one and forgotten by the other.
  function captureSessionState() {
    return {
      activeTab: activeTab,
      serviceTab: serviceTab,
      lastSearchQuery: lastSearchQuery,
      lastSortOrder: lastSortOrder,
      activeCategory: activeCategory,
      activeGraphCategories: Array.from(activeGraphCategories),
      activeLetterFilter: activeLetterFilter,
      hideInactiveClients: clientFilter === 'active',  // back-compat
      clientFilter: clientFilter,
      contextFilter: contextFilter,
      selectedFactId: selectedFactId,
      selectedClientId: selectedClientId,
      selectedContextId: selectedContextId,
      diarySearchQuery: diarySearchQuery,
      diaryMonthYear: diaryMonthYear,
      selectedDiaryDate: selectedDiaryDate,
      selectedMonth: selectedMonth,
      activeDiaryId: activeDiaryId,
      activeLiveTranscriptionId: activeLiveTranscriptionId,
      liveTab: liveTab,
      isBuildMode: isBuildMode,
      buildGraphNodes: Array.from(buildGraphNodes)
    };
  }

  function applySessionState(state) {
    if (!state) return;
    if (state.activeTab) activeTab = state.activeTab;
    // Validated by loadSessionState before it calls here: a sub-tab name that
    // has since been renamed would otherwise clear every panel's `active` class.
    if (SERVICE_TABS.indexOf(state.serviceTab) !== -1) serviceTab = state.serviceTab;
    if (state.lastSearchQuery !== undefined) lastSearchQuery = state.lastSearchQuery;
    if (state.lastSortOrder !== undefined) lastSortOrder = state.lastSortOrder;
    if (state.activeCategory !== undefined) activeCategory = state.activeCategory;
    if (state.activeGraphCategories !== undefined) activeGraphCategories = new Set(state.activeGraphCategories);
    if (state.activeLetterFilter !== undefined) activeLetterFilter = state.activeLetterFilter;
    if (state.clientFilter !== undefined) clientFilter = state.clientFilter;
    else if (state.hideInactiveClients !== undefined) clientFilter = state.hideInactiveClients ? 'active' : 'all';
    hideInactiveClients = clientFilter === 'active';  // back-compat
    if (state.contextFilter !== undefined) contextFilter = state.contextFilter;
    if (state.selectedFactId !== undefined) selectedFactId = state.selectedFactId;
    if (state.selectedClientId !== undefined) selectedClientId = state.selectedClientId;
    if (state.selectedContextId !== undefined) selectedContextId = state.selectedContextId;

    if (state.diarySearchQuery !== undefined) diarySearchQuery = state.diarySearchQuery;
    if (state.diaryMonthYear !== undefined) diaryMonthYear = state.diaryMonthYear;
    if (state.selectedDiaryDate !== undefined) selectedDiaryDate = state.selectedDiaryDate;
    if (state.selectedMonth !== undefined) selectedMonth = state.selectedMonth;
    if (state.activeDiaryId !== undefined) activeDiaryId = state.activeDiaryId;
    if (state.activeLiveTranscriptionId !== undefined) activeLiveTranscriptionId = state.activeLiveTranscriptionId;
    if (LIVE_TABS.indexOf(state.liveTab) !== -1) liveTab = state.liveTab;

    if (state.isBuildMode !== undefined) isBuildMode = state.isBuildMode;
    if (state.buildGraphNodes !== undefined) buildGraphNodes = new Set(state.buildGraphNodes);

    const searchEl = document.getElementById('search-query');
    if (searchEl && state.lastSearchQuery !== undefined) searchEl.value = lastSearchQuery;
    const sortEl = document.getElementById('sort-order');
    if (sortEl && state.lastSortOrder !== undefined) sortEl.value = lastSortOrder;
    const diaryEl = document.getElementById('diary-search-input');
    if (diaryEl && state.diarySearchQuery !== undefined) diaryEl.value = diarySearchQuery;
  }

  function saveSessionState() {
    try {
      localStorage.setItem('mem_vault_session_state', JSON.stringify(captureSessionState()));
    } catch(e) {
      console.error("Failed to save session state", e);
    }
  }

  function loadSessionState() {
    try {
      const saved = localStorage.getItem('mem_vault_session_state');
      if (saved) {
        const state = JSON.parse(saved);
        // Validated against the lists because this is read from localStorage
        // before any panel has rendered (see applySessionState).
        if (SERVICE_TABS.indexOf(state.serviceTab) === -1) delete state.serviceTab;
        if (LIVE_TABS.indexOf(state.liveTab) === -1) delete state.liveTab;
        applySessionState(state);
      }
    } catch(e) {
      console.warn("Failed to load session state", e);
    }
  }

  // Browser history for followed record links. Each entry carries its own
  // view snapshot so Back/Forward restore filters and selection together,
  // while the namespaced hash keeps Setup anchors out of the record space.
  let _bootMemories = null;
  let _bootDiary = null;

  function _decodeHashPart(part) {
    try {
      return decodeURIComponent(part);
    } catch(e) {
      return null;
    }
  }

  function parseNavHash(hash) {
    const h = hash || '';
    const rec = /^#record\/(fact|diary)\/([^/]+)$/.exec(h);
    if (rec) {
      const id = _decodeHashPart(rec[2]);
      return id === null ? null : { kind: rec[1], id: id };
    }
    const sel = /^#(client|context)\/([^/]+)$/.exec(h);
    if (sel) {
      const id = _decodeHashPart(sel[2]);
      return id === null ? null : { kind: sel[1], id: id };
    }
    const live = /^#live\/([^/]+)(?:\/([^/]+))?$/.exec(h);
    if (live) {
      const id = _decodeHashPart(live[1]);
      if (id === null) return null;
      let tab = 'transcription';
      if (live[2] !== undefined) {
        tab = _decodeHashPart(live[2]);
        if (LIVE_TABS.indexOf(tab) === -1) return null;
      }
      return { kind: 'live', id: id, tab: tab };
    }
    const tabM = /^#tab\/([^/]+)(?:\/([^/]+))?$/.exec(h);
    if (tabM) {
      const tab = _decodeHashPart(tabM[1]);
      if (tab === null || NAV_TABS.indexOf(tab) === -1) return null;
      let sub = null;
      if (tabM[2] !== undefined) {
        if (tab !== 'service' && tab !== 'live') return null;
        sub = _decodeHashPart(tabM[2]);
        if (sub === null) return null;
        if (tab === 'service' && SERVICE_TABS.indexOf(sub) === -1) return null;
        if (tab === 'live' && LIVE_TABS.indexOf(sub) === -1) return null;
      } else if (tab === 'service' || tab === 'live') {
        // These two only exist with a sub-tab selected.
        return null;
      }
      return { kind: 'tab', tab: tab, sub: sub };
    }
    return null;
  }

  function recordHash(kind, id) {
    return '#record/' + kind + '/' + encodeURIComponent(id);
  }

  // Canonical history entry hash for a captured session snapshot. Every push
  // and comparison goes through this one mapping so tab and selection forms
  // cannot disagree.
  function _canonicalViewHash(state) {
    const s = state || captureSessionState();
    const tab = s.activeTab || 'memories';
    const enc = encodeURIComponent;
    if (tab === 'memories') {
      return s.selectedFactId ? recordHash('fact', s.selectedFactId) : '#tab/memories';
    }
    if (tab === 'diary') {
      return s.activeDiaryId ? recordHash('diary', s.activeDiaryId) : '#tab/diary';
    }
    if (tab === 'clients') {
      if (s.selectedContextId) return '#context/' + enc(s.selectedContextId);
      if (s.selectedClientId) return '#client/' + enc(s.selectedClientId);
      return '#tab/clients';
    }
    if (tab === 'live') {
      const liveTab = s.liveTab || 'transcription';
      if (s.activeLiveTranscriptionId) {
        return '#live/' + enc(s.activeLiveTranscriptionId)
          + (liveTab !== 'transcription' ? '/' + enc(liveTab) : '');
      }
      return '#tab/live/' + enc(liveTab);
    }
    if (tab === 'service') {
      return '#tab/service/' + enc(s.serviceTab || 'users');
    }
    return '#tab/' + enc(tab);
  }

  let _historySuppress = 0;
  let _historyEntryHash = null;

  function _muteHistory(fn) {
    _historySuppress += 1;
    try {
      return fn();
    } finally {
      _historySuppress -= 1;
    }
  }

  // Central history writer: tab and selection changes push one canonical entry
  // per distinct view, and composite navigation mutes intermediate pushes.
  function pushViewHistory() {
    if (_historySuppress > 0) return;
    const state = captureSessionState();
    const hash = _canonicalViewHash(state);
    if (hash === _historyEntryHash) return;
    try {
      history.pushState(state, '', hash);
      _historyEntryHash = hash;
      // A real navigation supersedes any in-flight restore: without this a
      // slow restore could overwrite the new view and replace its state.
      _historyRestoreToken += 1;
    } catch(e) {
      // Sandboxed contexts may refuse the History API; navigation still works.
    }
  }

  function seedHistoryState() {
    try {
      _historyEntryHash = _canonicalViewHash(captureSessionState());
      history.replaceState(captureSessionState(), '', location.href);
    } catch(e) {
      // Sandboxed contexts may refuse the History API; navigation still works.
    }
  }

  async function handleNavClick(event) {
    const target = event && event.target && event.target.closest
      ? event.target.closest('.link-content[data-nav-kind][data-nav-id]') : null;
    if (!target) return;
    const kind = target.dataset.navKind;
    const id = target.dataset.navId;
    if ((kind !== 'fact' && kind !== 'diary') || !id) return;
    // A previous link click's deferred selection must not land after this one.
    if (typeof cancelPendingJump === 'function') cancelPendingJump();
    cancelPendingDiaryDate();
    if (_bootMemories) await _bootMemories;
    if (_bootDiary) await _bootDiary;
    if (kind === 'fact') {
      _muteHistory(() => {
        jumpToMemory(id);
        // jumpToMemory defers selectFact by 100 ms; stamp the destination now
        // so the pushed snapshot matches the record the hash points at.
        selectedFactId = id;
      });
    } else {
      _muteHistory(() => {
        switchTab('diary');
        selectDiaryEntry(id);
      });
    }
    pushViewHistory();
  }

  let _historyRestoreToken = 0;
  let _historyPopped = false;
  let _historyPoppedTimer = null;

  function _armPoppedGuard() {
    _historyPopped = true;
    if (_historyPoppedTimer) clearTimeout(_historyPoppedTimer);
    _historyPoppedTimer = setTimeout(() => {
      _historyPopped = false;
      _historyPoppedTimer = null;
    }, 0);
  }

  function _consumePoppedGuard() {
    if (!_historyPopped) return false;
    _historyPopped = false;
    if (_historyPoppedTimer) {
      clearTimeout(_historyPoppedTimer);
      _historyPoppedTimer = null;
    }
    return true;
  }

  function _navDestinationState(dest) {
    const state = captureSessionState();
    if (dest.kind === 'fact' || dest.kind === 'diary') {
      state.activeTab = dest.kind === 'fact' ? 'memories' : 'diary';
      state.selectedFactId = dest.kind === 'fact' ? dest.id : null;
      state.activeDiaryId = dest.kind === 'diary' ? dest.id : null;
      return state;
    }
    if (dest.kind === 'client') {
      state.activeTab = 'clients';
      state.selectedClientId = dest.id;
      state.selectedContextId = null;
      return state;
    }
    if (dest.kind === 'context') {
      const sameContext = state.selectedContextId === dest.id;
      state.activeTab = 'clients';
      state.selectedContextId = dest.id;
      // Keep the client only when the current snapshot already pairs this
      // project with it; otherwise restore resolves the owning client from
      // loadClients()/selectContext().
      if (!sameContext) state.selectedClientId = null;
      return state;
    }
    if (dest.kind === 'live') {
      state.activeTab = 'live';
      state.activeLiveTranscriptionId = dest.id;
      state.liveTab = dest.tab || 'transcription';
      return state;
    }
    if (dest.kind === 'tab') {
      state.activeTab = dest.tab;
      if (dest.sub) {
        if (dest.tab === 'service') state.serviceTab = dest.sub;
        else if (dest.tab === 'live') state.liveTab = dest.sub;
      }
      if (dest.tab === 'memories') state.selectedFactId = null;
      else if (dest.tab === 'diary') state.activeDiaryId = null;
      else if (dest.tab === 'clients') {
        state.selectedClientId = null;
        state.selectedContextId = null;
      } else if (dest.tab === 'live') state.activeLiveTranscriptionId = null;
    }
    return state;
  }

  // Single restore path for popstate, hashchange and boot deep links. Never
  // writes history: every entry's state is already the snapshot to restore.
  async function restoreHistoryState(state) {
    // A link click's deferred selectFact must not outlive a Back/Forward.
    if (typeof cancelPendingJump === 'function') cancelPendingJump();
    cancelPendingDiaryDate();
    const token = ++_historyRestoreToken;
    // Boot awaits run before muting: a slow initial load must not hold the
    // global suppression counter while unrelated user navigation runs.
    if (_bootMemories) await _bootMemories;
    if (_bootDiary) await _bootDiary;
    if (token !== _historyRestoreToken) return;
    const snapshot = state || captureSessionState();
    const tab = snapshot.activeTab || 'memories';
    // Keep suppression narrow: only the synchronous restore calls below are
    // muted, so awaits (loadClients/openLiveTranscription) do not swallow an
    // unrelated user navigation that happens while they are in flight.
    _muteHistory(() => {
      applySessionState(snapshot);
      switchTab(tab);
      // Filter controls paint from the same globals on their own cadence, so
      // restoring the snapshot must repaint them too: otherwise Back restores
      // the filtered list while the chips and scope button still show the
      // cleared filters left by jumpToMemory.
      if (typeof renderCategorySidebar === 'function') renderCategorySidebar();
      if (typeof renderAlphabetFilter === 'function') renderAlphabetFilter();
      if (typeof renderGraphCategorySidebar === 'function') renderGraphCategorySidebar();
      if (typeof renderClientFilterSelect === 'function') renderClientFilterSelect();
      else if (typeof _cfUpdateBtn === 'function') _cfUpdateBtn();
      if (typeof _applyDiaryPanelState === 'function') _applyDiaryPanelState();
      if (tab === 'memories') {
        renderMemories();
        if (snapshot.selectedFactId) selectFact(snapshot.selectedFactId, {history: false});
        else clearFactPane();
      } else if (tab === 'diary') {
        if (snapshot.activeDiaryId) selectDiaryEntry(snapshot.activeDiaryId, {history: false});
        else if (typeof clearDiaryView === 'function') clearDiaryView();
      }
    });
    if (tab === 'clients') {
      if (typeof loadClients === 'function') {
        try { await loadClients(); } catch(e) { /* loadClients reports its own error */ }
      }
      if (token !== _historyRestoreToken) return;
      _muteHistory(() => {
        if (snapshot.selectedContextId && typeof selectContext === 'function') {
          selectContext(snapshot.selectedContextId, snapshot.selectedClientId || null);
        } else if (snapshot.selectedClientId && typeof selectClient === 'function') {
          selectClient(snapshot.selectedClientId);
        } else {
          const layout = document.querySelector('.clients-layout');
          if (layout) layout.classList.remove('detail-open');
        }
      });
    } else if (tab === 'live') {
      _muteHistory(() => {
        if (typeof switchLiveTab === 'function') {
          switchLiveTab(snapshot.liveTab || 'transcription', {silent: true});
        }
      });
      if (snapshot.activeLiveTranscriptionId &&
          typeof openLiveTranscription === 'function') {
        await openLiveTranscription(snapshot.activeLiveTranscriptionId, {background: true});
        if (token !== _historyRestoreToken) return;
      }
    }
    _historyEntryHash = _canonicalViewHash(captureSessionState());
    return token;
  }

  function _replaceResolvedHistoryState(expectedToken) {
    if (expectedToken === undefined || expectedToken !== _historyRestoreToken) return;
    try {
      history.replaceState(captureSessionState(), '', location.href);
    } catch(e) {
      // Sandboxed contexts may refuse the History API; navigation still works.
    }
    _historyEntryHash = _canonicalViewHash(captureSessionState());
  }

  function initRecordHistory() {
    window.addEventListener('popstate', (e) => {
      // Back/Forward also fires hashchange when the fragment changes; the
      // popstate snapshot is authoritative, so suppress that hashchange.
      _armPoppedGuard();
      restoreHistoryState(e && e.state);
    });
    window.addEventListener('hashchange', () => {
      if (_consumePoppedGuard()) return;
      const dest = parseNavHash(location.hash);
      if (!dest) return;  // #setup-connect and other anchors are not record nav
      restoreHistoryState(_navDestinationState(dest)).then(_replaceResolvedHistoryState);
    });
    const dest = parseNavHash(location.hash);
    if (dest) {
      // URL wins over localStorage on a reload or fresh tab; align the seeded
      // entry's state with the record actually resolved from the hash.
      restoreHistoryState(_navDestinationState(dest)).then(_replaceResolvedHistoryState);
    }
  }

  // Load session state immediately upon script parsing so globals are populated
  loadSessionState();

  /* ── Icons ──────────────────────────────────────────────────────────────
     The renderers build markup in the browser, so they cannot call the Jinja
     macro in partials/icons.html; this map is the same vocabulary and
     tests.test_dashboard_theme pins the two copies equal. Decorative by
     default: an icon-only control carries its own aria-label. */
  const ICON_PATHS = {
    memories: '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M8 9h8M8 13h5"/>',
    diary: '<path d="M4 5a2 2 0 0 1 2-2h12v18H6a2 2 0 0 1-2-2z"/><path d="M4 17h14"/><path d="M8 7h6"/>',
    live: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/>',
    chat: '<path d="M21 12a8 8 0 0 1-8 8H7l-4 3V12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8z"/>',
    graph: '<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="12" cy="18" r="2.5"/><path d="M8.2 7.2l6 9.2M15.8 7.2l-6 9.2"/>',
    clients: '<rect x="4" y="3" width="16" height="18" rx="1"/><path d="M9 7h2M13 7h2M9 11h2M13 11h2M9 15h2M13 15h2"/><path d="M10 21v-3h4v3"/>',
    actions: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
    setup: '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3"/><path d="M1 14h6M9 8h6M17 16h6"/>',
    service: '<rect x="3" y="4" width="18" height="7" rx="1"/><rect x="3" y="13" width="18" height="7" rx="1"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    more: '<path d="M3 6h18M3 12h18M3 18h18"/>',
    close: '<path d="M18 6L6 18M6 6l12 12"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>',
    moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.35-4.35"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    menu: '<circle cx="12" cy="5" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="12" cy="19" r="1"/>',
    share: '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.6 13.5l6.8 4M15.4 6.5l-6.8 4"/>',
    trash: '<path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/>',
    edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4z"/>',
    check: '<path d="M20 6L9 17l-5-5"/>',
    alert: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><path d="M12 9v4M12 17h.01"/>',
  };

  function icon(name) {
    const body = ICON_PATHS[name];
    if (!body) return '';
    return '<svg class="icon" width="20" height="20" viewBox="0 0 24 24" fill="none" '
      + 'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
      + 'stroke-linejoin="round" aria-hidden="true" focusable="false" '
      + 'data-icon="' + name + '">' + body + '</svg>';
  }

  // A one-pattern empty state: muted ink, an optional decorative icon and an
  // optional hint, instead of each list inventing its own muted paragraph.
  function emptyState(message, opts) {
    const o = opts || {};
    return '<div class="empty-state">'
      + (o.icon ? icon(o.icon) : '')
      + '<p>' + message + '</p>'
      + (o.hint ? '<p class="empty-state-hint">' + o.hint + '</p>' : '')
      + '</div>';
  }

  /* ── Theme ──────────────────────────────────────────────────────────────
     The pre-paint script in dashboard.html has already set data-theme on
     <html> from localStorage, else the OS preference -- that attribute is the
     single source of truth here, never a local variable, so a toggle and an
     OS change cannot disagree about the current theme. The storage key is
     duplicated there on purpose; keep the two in step (mv-theme). */
  const THEME_KEY = 'mv-theme';

  // Both toggles name the *action*, not the state: in dark mode they offer
  // light. A button whose name changes with the theme is not a toggle
  // button, so there is no aria-pressed to carry -- it would always describe
  // the theme the label is *not* naming. The visible short label stays a
  // prefix of the accessible name (label-in-name).
  function syncThemeButtons(theme) {
    const dark = theme === 'dark';
    const glyph = dark ? 'sun' : 'moon';
    const action = dark ? 'Switch to light mode' : 'Switch to dark mode';
    const short = dark ? 'Light mode' : 'Dark mode';
    document.querySelectorAll('[data-theme-toggle]').forEach((btn) => {
      btn.setAttribute('aria-label', action);
      btn.setAttribute('title', action);
      const iconEl = btn.querySelector('.theme-toggle-icon');
      if (iconEl) iconEl.innerHTML = icon(glyph);
      const labelEl = btn.querySelector('.theme-toggle-label');
      if (labelEl) labelEl.textContent = short;
    });
  }

  // persist:false is for the OS listener: following the system must not turn
  // the system's value into an explicit choice, or the next OS change is
  // ignored forever. A user toggle always persists.
  function applyTheme(theme, opts) {
    const next = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.theme = next;
    if (!opts || opts.persist !== false) {
      try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* storage unavailable */ }
    }
    syncThemeButtons(next);
    // vis draws on a canvas and cannot resolve CSS variables; this is how
    // graph.js learns to re-read its palette.
    document.dispatchEvent(new CustomEvent('themechange', {detail: {theme: next}}));
  }

  function toggleTheme() {
    applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
  }

  // Follow the OS only while the user has not chosen: a stored value wins.
  if (window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', (event) => {
      let stored = null;
      try { stored = localStorage.getItem(THEME_KEY); } catch (e) { /* storage unavailable */ }
      // Only a value this app writes is a choice; a stale or hand-edited
      // value must not freeze the theme out of following the OS.
      if (stored === 'dark' || stored === 'light') return;
      applyTheme(event.matches ? 'dark' : 'light', {persist: false});
    });
  }
  // Sync the buttons with what the head script applied; this must not persist,
  // or an OS-derived default would be frozen into a stored choice.
  syncThemeButtons(document.documentElement.dataset.theme || 'light');

  /* ── Browser-extension noise ────────────────────────────────────────────
     Chrome reports an extension's own failure as an unhandled rejection
     attributed to the page it injected into: "Could not establish connection.
     Receiving end does not exist." is `chrome.runtime.sendMessage` with no
     listener. No page script can call that API and the string appears nowhere
     in this repository, so it is not ours to fix -- but an "Uncaught (in
     promise)" line makes the console look like the app is broken. Downgraded
     to a labelled warning rather than hidden: the extension that owns it is
     the only place it can be fixed, and any other rejection still surfaces. */
  function isExtensionMessagingError(message) {
    return /Could not establish connection|Receiving end does not exist/i
      .test(String(message || ''));
  }
  window.addEventListener('unhandledrejection', (event) => {
    const reason = event && event.reason;
    const message = (reason && (reason.message || reason)) || '';
    if (!isExtensionMessagingError(message)) return;
    if (event.preventDefault) event.preventDefault();
    console.warn('[gui] browser-extension messaging error ignored (not from this app):',
                 message);
  });

  /* ── Live notes capture ────────────────────────────────────────────────
     Browser half of the live-notes stream. The mic is captured by the
     vendored AudioWorklet from asr-mcp, which resamples to 16 kHz and posts
     Int16 blocks. Each block is wrapped in the legacy 8-byte frame header
     (channel, sequence) and sent to /api/live/stream/<transcriptionId>, where
     the server proxies it to asr-mcp and persists the returned segments.

     The worklet declares numberOfOutputs: 0, so it is not connected to
     ctx.destination -- connecting it would play the mic back. That is exactly
     how asr-mcp's own live.js drives it.

     Pause keeps the mic and the AudioContext alive but stops sending frames;
     the server closes its upstream connection so asr-mcp flushes the current
     turn, then replies {"type":"paused"}. Resume reuses the same microphone
     and lets the server open a fresh upstream at the stored time offset. */
  const LiveCapture = {
    ws: null,
    ctx: null,
    stream: null,
    source: null,
    node: null,
    seq: 0,
    active: false,
    paused: false,
    handlers: {},
    blocksSent: 0,
    silenceTimer: null,

    _emit(type, payload) {
      const fn = this.handlers[type];
      if (typeof fn === 'function') {
        try { fn(payload); } catch (e) { console.warn('LiveCapture handler failed', type, e); }
      }
    },

    _wsUrl(transcriptionId) {
      const url = new URL(apiBase + '/live/stream/' + encodeURIComponent(transcriptionId),
                          window.location.href);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      return url.toString();
    },

    async start(transcriptionId, handlers) {
      const attempt = (this._startAttempt || 0) + 1;
      this._startAttempt = attempt;
      this.handlers = handlers || {};
      if (this.active) await this.stop(true);
      this.seq = 0;
      this.paused = false;
      this.blocksSent = 0;

      try {
        // Audio first, and before any other await. See _ensureAudio(): the
        // context has to be created and resumed while the click is still
        // counting as user activation, or the browser starts it suspended and
        // the worklet never runs -- an open socket with no audio, silently.
        await this._ensureAudio();
        await this._ensureMic();
        await this._openSocket(transcriptionId);
        this._connectWorklet();
        this.active = true;
        this._emit('started', {});
        this._watchForSilence();
        return attempt;
      } catch (e) {
        // A stale start must not stop the newer capture that replaced it or
        // dispatch its error through the newer session's handlers.
        if (attempt === this._startAttempt) {
          await this.stop(true);
          this._emit('error', e);
        }
        throw e;
      }
    },

    async _ensureAudio() {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) throw new Error('This browser cannot capture audio (AudioContext is unavailable).');
      if (!this.ctx) this.ctx = new Ctx();
      if (this.ctx.state === 'suspended') await this.ctx.resume();
      if (this.ctx.state !== 'running') {
        // A suspended context never runs the audio graph, so process() is never
        // called and not one byte reaches the socket. There is no error to see
        // anywhere else, so the refusal has to be said here.
        throw new Error('The browser blocked audio (the audio context is ' + this.ctx.state +
          '). Click Start again, or allow audio for this site in the address-bar permissions.');
      }
      await this.ctx.audioWorklet.addModule(apiBase + '/live/worklet.js');
    },

    async _ensureMic() {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error('This browser cannot capture a microphone (getUserMedia is unavailable).');
      }
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: false,
        },
        video: false,
      });
    },

    _watchForSilence() {
      this._clearSilenceWatch();
      this.silenceTimer = setTimeout(() => {
        this.silenceTimer = null;
        if (!this.active || this.paused || this.blocksSent > 0) return;
        this._emit('silent', new Error('No microphone audio has reached the server yet. '
          + 'The browser may have started the audio context suspended -- stop and start '
          + 'the recording again, and allow audio for this site.'));
      }, 12000);
    },

    _clearSilenceWatch() {
      if (!this.silenceTimer) return;
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    },

    _openSocket(transcriptionId) {
      return new Promise((resolve, reject) => {
        let settled = false;
        const ws = new WebSocket(this._wsUrl(transcriptionId));
        this.ws = ws;
        // A stopped socket can outlive its capture for the safety-close grace
        // window. Only the socket that still owns `this.ws` may mutate capture
        // state or dispatch through the current session's handlers.
        const owns = () => this.ws === ws;
        const timer = setTimeout(() => {
          if (settled) return;
          settled = true;
          try { ws.close(); } catch (e) { /* already closed */ }
          reject(new Error('The live transcription service did not answer in time.'));
        }, 10000);

        ws.onopen = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (!owns()) {
            try { ws.close(); } catch (e) { /* already closed */ }
            reject(new Error('The live transcription connection was stopped.'));
            return;
          }
          this._emit('open', {});
          resolve();
        };
        ws.onerror = () => {
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            reject(new Error('Could not open the live transcription connection.'));
          } else if (owns()) {
            this._emit('error', new Error('The live transcription connection failed.'));
          }
        };
        ws.onclose = (ev) => {
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            reject(new Error(ev.reason || 'The live transcription connection was refused.'));
          }
          if (!owns()) return;
          const wasActive = this.active;
          this.active = false;
          this._teardownAudio();
          this.ws = null;
          this._emit('closed', {code: ev.code, reason: ev.reason, wasActive});
        };
        ws.onmessage = (ev) => {
          if (!owns()) return;
          let payload = ev.data;
          if (typeof payload === 'string') {
            try { payload = JSON.parse(payload); } catch (e) { return; }
            if (payload && payload.type === 'paused') this.paused = true;
            if (payload && payload.type === 'resumed') this.paused = false;
          }
          this._emit('message', payload);
        };
      });
    },

    _connectWorklet() {
      this.source = this.ctx.createMediaStreamSource(this.stream);
      this.node = new AudioWorkletNode(this.ctx, 'live-capture', {
        numberOfInputs: 1,
        numberOfOutputs: 0,
        channelCount: 1,
        channelCountMode: 'explicit',
        processorOptions: {
          sampleRate: this.ctx.sampleRate,
          autoLevel: true,
        },
      });
      this.node.port.onmessage = (ev) => {
        const data = ev.data;
        if (!data || !data.pcm || !data.pcm.length) return;
        this._sendPcm(data.pcm);
        // The level is computed from the same block that was just sent, so the
        // meter cannot show audio the socket never received, and it is muted
        // while paused because the block was not sent then either. Throttled to
        // every fourth block: a DOM write per 32ms block is more refresh than
        // a five-bar meter can express.
        if (this.paused || !this.active) return;
        this._levelBlocks = (this._levelBlocks || 0) + 1;
        if (this._levelBlocks % 4) return;
        const pcm = data.pcm;
        let sum = 0;
        for (let i = 0; i < pcm.length; i++) {
          const v = pcm[i] / 32768;   // the worklet posts 16-bit PCM
          sum += v * v;
        }
        this._emit('level', Math.min(1, Math.sqrt(sum / pcm.length) * 3));
      };
      this.source.connect(this.node);
    },

    _sendPcm(pcm) {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      if (this.paused || !this.active) return;
      const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
      const packet = new Uint8Array(8 + bytes.byteLength);
      const view = new DataView(packet.buffer);
      view.setUint32(0, 0, true);                 // channel 0 = microphone
      view.setUint32(4, (this.seq++ >>> 0), true); // sequence, little endian
      packet.set(bytes, 8);
      try {
        this.ws.send(packet.buffer);
        this.blocksSent += 1;
      } catch (e) {
        this._emit('error', new Error('Could not send microphone audio: ' + e.message));
      }
    },

    pause() {
      if (!this.active || this.paused) return false;
      this.paused = true;
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify({type: 'pause'}));
      }
      this._emit('pausing', {});
      return true;
    },

    resume() {
      if (!this.active || !this.paused) return false;
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify({type: 'resume'}));
      }
      this._emit('resuming', {});
      return true;
    },

    async stop(silent) {
      const wasActive = this.active;
      this.active = false;
      const ws = this.ws;
      this.ws = null;
      if (ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({type: 'stop'})); } catch (e) { /* closing */ }
        // The server drains the ASR tail and its segment writer before closing
        // (bounded cleanup up to ~31 s). Give it that full window so the last
        // transcript arrives live, then close the socket ourselves so a stuck
        // connection cannot leave the recorder stuck.
        setTimeout(() => { try { ws.close(); } catch (e) { /* closed */ } }, LIVE_STOP_CLOSE_GRACE_MS);
      }
      this._teardownAudio();
      if (!silent && wasActive) this._emit('stopped', {});
    },

    _teardownAudio() {
      this._clearSilenceWatch();
      try { if (this.node) this.node.port.onmessage = null; } catch (e) { /* ignore */ }
      try { if (this.source) this.source.disconnect(); } catch (e) { /* ignore */ }
      try { if (this.node) this.node.disconnect(); } catch (e) { /* ignore */ }
      try { if (this.stream) this.stream.getTracks().forEach(t => t.stop()); } catch (e) { /* ignore */ }
      try { if (this.ctx && this.ctx.state !== 'closed') this.ctx.close(); } catch (e) { /* ignore */ }
      this.node = null;
      this.source = null;
      this.stream = null;
      this.ctx = null;
    },
  };

  function init() {
    initSidebar();
    _applyMemoriesPanelState();
    _applyDiaryPanelState();
    _bootMemories = loadMemories();
    _bootDiary = loadDiary();
    seedHistoryState();
    initRecordHistory();
    document.addEventListener('click', handleNavClick);
    loadWhoami();
    loadClients();   // populate clientListCache + clientActiveMap for the filter dropdown
    loadSharedWithMe();
    if (document.getElementById('page-service')) loadSavepoints();  // admin only; deduped against switchTab('service')
    loadPSKs();  // same deal as loadSavepoints
    loadAsrToken();
    loadSkills();
    initSSE();
    initStatusStream();
    _muteHistory(() => switchTab(activeTab));
  }

  function toast(msg, ms=2500) {
    const el = document.getElementById('toast');
    el.textContent = msg; el.classList.add('show');
    setTimeout(() => el.classList.remove('show'), ms);
  }

  /* ── Server status ──────────────────────────────────────────────────────
     One snapshot per change, pushed over SSE from a single poller in the
     server. There is deliberately no refresh interval here: the poller owns
     the cadence, and it pushes only when the fingerprint in
     status_monitor.signature() changes. The keep-alive countdown is the one
     thing the browser ticks itself, because the server keeps that timestamp
     out of the fingerprint precisely so a quiet vault pushes nothing. */
  let serverStatus = null;
  let statusSource = null;
  let statusFallback = null;

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n <= 0) return '';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n : n.toFixed(n < 10 ? 1 : 0)) + ' ' + units[i];
  }

  function fmtEta(expiresAt) {
    if (!expiresAt) return '';
    const ms = new Date(expiresAt).getTime() - Date.now();
    if (!isFinite(ms)) return '';
    if (ms <= 0) return 'unloads now';
    const secs = Math.round(ms / 1000);
    if (secs < 60) return secs + 's';
    const mins = Math.round(secs / 60);
    if (mins < 60) return mins + 'm';
    const hrs = Math.floor(mins / 60);
    return hrs + 'h ' + (mins % 60) + 'm';
  }

  function initSSE() {
    console.log("[SSE] Initializing real-time event listener...");
    // Kept in a module-level binding so the Live panel can tell whether the
    // event bus is answering, and only fall back to polling when it is not.
    const eventSource = sseSource = new EventSource(`${apiBase}/events`);

    // The brief runs as a job, so its phases and result reach an open modal
    // here rather than through a polled endpoint.
    eventSource.addEventListener('brief_job', (e) => {
      try { onBriefJobEvent(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad brief_job payload', err); }
    });

    // A note job runs below the HTTP layer, so it published nothing and the
    // Live panel had to poll `/status` every 1.5 s to see it finish. It now
    // announces each state change; the poll is the fallback for a dead stream.
    eventSource.addEventListener('live_note_job', (e) => {
      try { onLiveJobEvent(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_note_job payload', err); }
    });

    // Each background note commit pushes the note snapshot itself, so the
    // pane updates in place instead of waiting for the job to end.
    eventSource.addEventListener('live_note_updated', (e) => {
      try { onLiveNoteUpdated(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_note_updated payload', err); }
    });

    // Reconstructed transcript updates arrive as full snapshots, alongside
    // the reconstruction job's status changes.
    eventSource.addEventListener('live_transcript_updated', (e) => {
      try { onLiveTranscriptUpdated(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_transcript_updated payload', err); }
    });
    eventSource.addEventListener('live_transcript_job', (e) => {
      try { onLiveTranscriptJob(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_transcript_job payload', err); }
    });
    eventSource.addEventListener('live_segment_added', (e) => {
      try { onLiveSegmentAdded(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_segment_added payload', err); }
    });
    eventSource.addEventListener('live_segment_updated', (e) => {
      try { onLiveSegmentUpdated(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_segment_updated payload', err); }
    });
    eventSource.addEventListener('live_transcriptions_changed', (e) => {
      try { onLiveTranscriptionsChanged(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_transcriptions_changed payload', err); }
    });

    // The audio gate is a property of an open socket, not a row, so these
    // pushes say whether the summarise buttons may work again. `live_gate_state`
    // is sent once on connect so a reconnect never needs a `/status` poll.
    eventSource.addEventListener('live_gate_released', (e) => {
      try { onLiveGateReleased(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_gate_released payload', err); }
    });
    eventSource.addEventListener('live_gate_state', (e) => {
      try { onLiveGateState(JSON.parse(e.data)); }
      catch (err) { console.warn('[SSE] bad live_gate_state payload', err); }
    });

    eventSource.addEventListener('memory_changed', async (e) => {
      const data = JSON.parse(e.data);
      console.log("[SSE] Memory change received:", data);

      if (data.action === 'delete') {
        memories = memories.filter(m => m.id !== data.id);
        if (graphLoaded && network) graphData.nodes.remove(data.id);
        if (selectedFactId === data.id) clearFactPane();
        renderCategorySidebar();
        renderAlphabetFilter();
      } else {
        // For add/update/merge, fetch the specific item to get full metadata and links
        try {
          const item = await api.get(`memories/${data.id || data.master_id}`);
          const idx = memories.findIndex(m => m.id === item.id);
          if (idx !== -1) memories[idx] = item;
          else memories.push(item);

          // Cascade: patch link target_name/target_text in all other facts that link to this item
          for (const m of memories) {
            if (m.id === item.id || !m.links) continue;
            let dirty = false;
            for (const lnk of m.links) {
              if (lnk.target_id === item.id) {
                lnk.target_name = item.name || item.text;
                lnk.target_text = item.text;
                dirty = true;
              }
            }
            // Re-render the open fact pane if its links changed
            if (dirty && selectedFactId === m.id) renderFactPane(m);
          }

          // Cascade: patch mention name/text in all diary entries that mention this fact
          for (const de of diaryEntries) {
            if (!de.mentions) continue;
            let dirty = false;
            for (const mn of de.mentions) {
              if (mn.id === item.id) {
                mn.name = item.name;
                mn.text = item.text;
                dirty = true;
              }
            }
            // Re-render the open diary entry if its mentions changed
            if (dirty && activeDiaryId === de.id) renderDiaryEntryView(de);
          }

          if (graphLoaded && network) {
            graphData.nodes.update({
              id: item.id,
              label: truncateText(item.name || item.text, 20),
              name: item.name || item.text,
              group: item.category
            });
          }
          // Refresh detail pane if this fact is selected
          if (selectedFactId === item.id) renderFactPane(item);
        } catch(err) { console.error("Failed to fetch updated memory", err); }
      }

      renderMemories();
      renderCategorySidebar();
      renderAlphabetFilter();
    });

    eventSource.addEventListener('graph_changed', async (e) => {
      const data = JSON.parse(e.data);
      console.log("[SSE] Graph change received:", data);

      // Refresh both source and target facts so link badges update on both sides
      for (const factId of [data.source_id, data.target_id].filter(Boolean)) {
        try {
          const updated = await api.get(`memories/${factId}`);
          const idx = memories.findIndex(m => m.id === factId);
          if (idx !== -1) { memories[idx] = updated; renderMemories(); renderCategorySidebar(); }
          if (selectedFactId === factId) renderFactPane(updated);
        } catch(_) {}
      }

      if (graphLoaded && network) {
        if (data.action === 'link') {
          const edgeId = `${data.source_id}_${data.target_id}_${data.rel_type}`;
          graphData.edges.update({
            id: edgeId,
            from: data.source_id,
            to: data.target_id,
            label: data.rel_type,
            arrows: 'to'
          });
        } else if (data.action === 'unlink') {
          // Remove any edges between these two nodes
          const edges = graphData.edges.get({
            filter: (item) => (item.from === data.source_id && item.to === data.target_id) || (item.from === data.target_id && item.to === data.source_id)
          });
          graphData.edges.remove(edges);
        }
      }
    });

    eventSource.addEventListener('diary_changed', async (e) => {
      const data = JSON.parse(e.data);
      try {
        const entry = await api.get(`diary/${data.id}`);
        const existingIdx = diaryEntries.findIndex(x => x.id === entry.id);
        if (existingIdx >= 0) {
          diaryEntries[existingIdx] = entry;
        } else {
          diaryEntries.unshift(entry);
        }
        renderDiaryMonthPager();
        renderDiarySidebar();
        if (!activeDiaryId) selectDiaryEntry(entry.id, {history:false});
      } catch(_) { loadDiary(); }
    });

    eventSource.onerror = () => {
      console.warn("[SSE] Connection lost. EventSource will automatically reconnect.");
    };
    eventSource.onopen = () => {
      // A reconnect can miss the terminal `live_note_job` event. Resync the
      // active panel with one detail read instead of polling `/status`.
      if (activeLiveTranscriptionId &&
          (liveJobActive(liveJob) || liveTranscriptJobActive(liveTranscriptJob))) {
        openLiveTranscription(activeLiveTranscriptionId, {
          force: true, silent: true, background: true,
        });
      }
      // Same for the brief modal: it holds a job id from the last stream, so
      // re-read the scope state rather than trusting a stream that dropped.
      resyncBrief();
    };

    eventSource.addEventListener('reclassify_done', async (e) => {
      console.log("[SSE] Reclassify done, refreshing memories and diary...");
      await Promise.all([loadMemories(), loadDiary()]);
    });
  }

  function switchTab(tab, opts) {
    // Any tab switch supersedes a deferred date jump from another screen.
    cancelPendingDiaryDate();
    // A tab name persisted in localStorage can outlive the tab itself — the
    // Deduplicate page moved off the rail (now under Service), so anyone who left it open has
    // 'deduplicate' saved here. Dereferencing a page div that no longer exists
    // would throw and take init() down with it, so unknown tabs fall back.
    const page = document.getElementById('page-' + tab);
    if (!page) {
      console.warn('Unknown tab "' + tab + '" in session state; falling back to memories');
      tab = 'memories';
    }
    activeTab = tab;
    document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
    document.getElementById('page-' + tab).classList.add('active');
    _syncNavActive(tab);
    // The drawer is the mobile nav: once a tab is chosen it has done its job
    // (this is also the on-load call, where it is already closed).
    if (_navIsMobile()) closeSidebar();
    if (tab === 'memories' && !memories.length) loadMemories();
    if (tab === 'diary' && !diaryEntries.length) loadDiary();
    if (tab === 'graph' && !graphLoaded) loadGraph();
    if (tab === 'clients') loadClients();
    if (tab === 'live') {
      switchLiveTab(liveTab, {silent: true});
      loadLiveLanguages();
      loadLive({force: true});
    }
    if (tab === 'setup') {
      loadPSKs();
      loadAsrToken();
    }
    // Through switchServiceTab, not straight to loadServiceData: the panel
    // classes have to be applied on entry, or a remembered sub-tab shows the
    // markup with no panel marked active and the Service tab looks blank.
    if (tab === 'service') switchServiceTab(serviceTab);
    saveSessionState();
    if (!(opts && opts.history === false)) pushViewHistory();
  }

  function showFactInMemories(id) {
    // Navigate to Memories tab and select the fact
    _muteHistory(() => {
      switchTab('memories');
      selectFact(id);
    });
    pushViewHistory();
  }

  async function startFactEditById(id) {
    // Navigate to Memories tab, select and immediately open edit for the fact
    _muteHistory(() => {
      switchTab('memories');
      selectFact(id);
    });
    pushViewHistory();
    await startFactEdit(id);
  }

  let _diaryDateTimer = null;
  function cancelPendingDiaryDate() {
    if (_diaryDateTimer !== null) {
      clearTimeout(_diaryDateTimer);
      _diaryDateTimer = null;
    }
  }

  function goToDiaryDate(dateStr) {
    if (!dateStr) return;
    cancelPendingDiaryDate();
    _muteHistory(() => switchTab('diary'));
    // Set the date filter to that date and navigate
    _diaryDateTimer = setTimeout(() => {
      _diaryDateTimer = null;
      _muteHistory(() => {
        selectedDiaryDate = dateStr;
        // parse year/month from dateStr "YYYY-MM-DD"
        const parts = dateStr.split('-');
        if (parts.length >= 2) {
          diaryMonthYear = { year: parseInt(parts[0]), month: parseInt(parts[1]) };
        }
        renderDiaryMonthPager();
        renderDiarySidebar();
        // auto-select first matching entry
        const entry = diaryEntries.find(e => (e.date || (e.timestamp || '').slice(0,10)) === dateStr);
        if (entry) selectDiaryEntry(entry.id);
      });
      pushViewHistory();
    }, 150);
  }

  const PSK_PREFIX = "{{PSK_PREFIX}}";
  const MCP_URL = "{{MCP_URL}}";
  const SESSION_MAX_AGE_DAYS = Math.round(Number("{{SESSION_MAX_AGE_DAYS}}"));
  (async () => {
    try { const info = await api.get('whoami'); document.getElementById('user-badge').textContent = '👤 ' + info.user; } catch(_) {}
    // The two forms whose markup ships with the page rather than being
    // rendered by a function: their toolbars are mounted onto the static
    // textareas once, here.
    mdEditorMount('new-text');
    mdEditorMount('diary-content');
    // May live in a later script when this continuation runs (the page then
    // loads it before onload), so call it only once it exists.
    if (typeof loadMemories === 'function') loadMemories();
  })();
  // This listener sits on `document` at module scope, which makes it live for
  // every keydown in the application -- so the share dialog was the one thing a
  // stray Escape could dismiss from any focused control anywhere on the page,
  // and it was the only non-explicit close path the dialog had. A dialog that
  // vanishes is indistinguishable, to the person using it, from a crash.
  //
  // The target check is what does the work; the listener cannot simply move
  // onto the overlay instead, because this script block is parsed before the
  // overlay's markup and a module-scope getElementById would resolve to null.
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const ov = document.getElementById('share-overlay');
    if (!ov || ov.hidden) return;
    if (!ov.contains(e.target)) return;
    closeShareDialog();
  });

  /* ── Navigation drawer ──────────────────────────────────────────────────
     One nav DOM: #sidebar is the desktop rail and, below the breakpoint, the
     off-canvas drawer that #more-toggle opens. `.open` on the sidebar is the
     only state -- the desktop sheet has no rule for it, the mobile block
     slides the drawer in and shows the backdrop. The body class is the
     scroll lock, styled only in the mobile block, and it is torn down here
     too so a drawer open when the viewport grows cannot leave the page
     locked. Focus goes back to #more-toggle on dismissal: the drawer is
     where keyboard focus came from, and it must not be left inside a
     translated-off panel. */
  const mobileNavQuery = window.matchMedia ? window.matchMedia('(max-width: 900px)') : null;

  function _navIsMobile() {
    return !!(mobileNavQuery && mobileNavQuery.matches);
  }

  function openSidebar() {
    const sidebar = document.getElementById('sidebar');
    if (!sidebar) return;
    sidebar.classList.add('open');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (backdrop) backdrop.hidden = false;
    if (_navIsMobile()) document.body.classList.add('sidebar-open');
  }

  // `restoreFocus` is false only for the implicit close on resize, where the
  // More button is no longer on screen and there is nothing to return to.
  function closeSidebar(restoreFocus = true) {
    const sidebar = document.getElementById('sidebar');
    const wasOpen = !!(sidebar && sidebar.classList.contains('open'));
    if (sidebar) sidebar.classList.remove('open');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (backdrop) backdrop.hidden = true;
    document.body.classList.remove('sidebar-open');
    if (wasOpen && restoreFocus) {
      const more = document.getElementById('more-toggle');
      if (more) more.focus();
    }
  }

  function _syncNavActive(tab) {
    // One pass over every surface: the sidebar and the bottom bar share the
    // .tab-btn/data-tab contract, so matching them together is what keeps a
    // tab that only one surface lists from leaving the other stale.
    document.querySelectorAll('.tab-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.tab === tab);
    });
  }

  function initSidebar() {
    const more = document.getElementById('more-toggle');
    if (more) more.addEventListener('click', openSidebar);
    const close = document.getElementById('sidebar-close');
    if (close) close.addEventListener('click', () => closeSidebar());
    const backdrop = document.getElementById('sidebar-backdrop');
    if (backdrop) backdrop.addEventListener('click', () => closeSidebar());
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      const sidebar = document.getElementById('sidebar');
      if (!sidebar || !sidebar.classList.contains('open')) return;
      closeSidebar();
    });
    if (mobileNavQuery && mobileNavQuery.addEventListener) {
      mobileNavQuery.addEventListener('change', (e) => {
        if (!e.matches) closeSidebar(false);
      });
    }
  }
