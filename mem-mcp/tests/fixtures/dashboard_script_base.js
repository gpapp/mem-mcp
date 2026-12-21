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
      + b('h2', 'H2', 'Heading — the ## Actions sections the register parses')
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
  let activeTab = 'memories';
  // Which Service sub-tab is open. Persisted alongside activeTab for the same
  // reason: an admin who is mid-repair when the browser closes should come back
  // to the repair panel, not to Users.
  const SERVICE_TABS = ['users', 'models', 'data'];
  let serviceTab = 'users';
  // Live notes. `liveTab` and the selected transcription are persisted with
  // the rest of the view state for the same reason as serviceTab: a reload
  // should land back on the pane the user was reading, not reset to the rail.
  const LIVE_TABS = ['transcription', 'notes'];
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

  function saveSessionState() {
    try {
      const state = {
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
      localStorage.setItem('mem_vault_session_state', JSON.stringify(state));
    } catch(e) {
      console.error("Failed to save session state", e);
    }
  }

  function loadSessionState() {
    try {
      const saved = localStorage.getItem('mem_vault_session_state');
      if (saved) {
        const state = JSON.parse(saved);
        if (state.activeTab) activeTab = state.activeTab;
        // Validated against the list, because this is read from localStorage
        // before any panel has rendered: a sub-tab name that has since been
        // renamed would otherwise clear every panel's `active` class on entry
        // and leave the Service tab blank with nothing in the console.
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

        if (state.diarySearchQuery !== undefined) diarySearchQuery = state.diarySearchQuery;
        if (state.diaryMonthYear !== undefined) diaryMonthYear = state.diaryMonthYear;
        if (state.selectedDiaryDate !== undefined) selectedDiaryDate = state.selectedDiaryDate;
        if (state.selectedMonth !== undefined) selectedMonth = state.selectedMonth;
        if (state.activeDiaryId !== undefined) activeDiaryId = state.activeDiaryId;
        if (state.activeLiveTranscriptionId !== undefined) activeLiveTranscriptionId = state.activeLiveTranscriptionId;
        if (LIVE_TABS.indexOf(state.liveTab) !== -1) liveTab = state.liveTab;

        if (state.isBuildMode !== undefined) isBuildMode = state.isBuildMode;
        if (state.buildGraphNodes !== undefined) buildGraphNodes = new Set(state.buildGraphNodes);
      }
    } catch(e) {
      console.warn("Failed to load session state", e);
    }
  }

  // Load session state immediately upon script parsing so globals are populated
  loadSessionState();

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
    loadMemories();
    loadDiary();
    loadWhoami();
    loadClients();   // populate clientListCache + clientActiveMap for the filter dropdown
    loadSharedWithMe();
    if (document.getElementById('page-service')) loadSavepoints();  // admin only; deduped against switchTab('service')
    loadPSKs();  // same deal as loadSavepoints
    loadAsrToken();
    loadSkills();
    initSSE();
    initStatusStream();
    switchTab(activeTab);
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

  function modelTitle(m) {
    const parts = [m.name];
    if ((m.roles || []).length) parts.push('roles: ' + m.roles.join(', '));
    if (m.family) parts.push(m.family);
    if (m.quantization) parts.push(m.quantization);
    if (m.resident) {
      parts.push('resident' + (m.processor ? ' on ' + m.processor : ''));
      parts.push(m.sizeVram ? fmtBytes(m.sizeVram) + ' of ' + fmtBytes(m.size) + ' in VRAM'
                             : fmtBytes(m.size) + ' in RAM');
      if (m.expiresAt) parts.push('unloads ' + fmtEta(m.expiresAt) + ' from now');
    } else {
      parts.push(m.installed ? 'installed, not loaded' : 'not installed');
    }
    return parts.join(' · ');
  }

  function statusDotClass(snap) {
    if (!snap) return '';
    if (!snap.ok) return 'down';
    return (snap.warnings && snap.warnings.length) ? 'warn' : 'ok';
  }

  function statusWidgetHtml(snap) {
    const dot = statusDotClass(snap);
    let head;
    if (!snap) {
      head = '<div class="srv-head"><span class="srv-dot"></span><span>status…</span></div>';
    } else if (snap.ok) {
      const label = (snap.version ? 'Ollama ' + escHtml(snap.version) : 'Ollama')
        + ' · ' + (snap.residentCount || 0) + ' loaded';
      head = `<div class="srv-head" title="${escHtml(snap.url || '')}"><span class="srv-dot ${dot}"></span><span>${label}</span></div>`;
    } else {
      head = `<div class="srv-head" title="${escHtml(snap.error || '')}"><span class="srv-dot down"></span><span>Ollama down</span></div>`;
    }

    let body;
    if (!snap) {
      body = '';
    } else if (!snap.ok) {
      body = `<div class="srv-empty">${escHtml(snap.error || 'no answer')}</div>`;
    } else if ((snap.warnings || []).length) {
      body = `<div class="srv-empty srv-warn">${escHtml(snap.warnings[0])}</div>`;
    } else {
      const resident = (snap.models || []).filter(m => m.resident);
      body = resident.length
        ? resident.map(m => {
            const gpu = /GPU/.test(m.processor || '');
            return `<div class="srv-model" title="${escHtml(modelTitle(m))}">` +
              `<span class="name">${escHtml(m.name)}</span>` +
              `<span class="proc ${gpu ? 'srv-gpu' : 'srv-cpu'}">${escHtml(m.processor || 'loaded')}</span></div>` +
              `<div class="srv-sub">${escHtml((m.roles || []).join(' · ') || 'unconfigured')} · ` +
              `<span class="srv-eta" data-eta="${escHtml(m.expiresAt || '')}">${escHtml(fmtEta(m.expiresAt))}</span></div>`;
          }).join('')
        : '<div class="srv-empty">no models loaded</div>';
    }

    // The maintenance lock is per user and a reclassify holds it for the whole
    // run, so it is the one thing here that explains a vault that is up but
    // not answering.
    const jobs = Object.entries((snap && snap.maintenance) || {});
    const maint = jobs.length
      ? `<div class="srv-maint">🔒 ${jobs.map(([u, op]) => `${escHtml(op)} <span class="srv-sub">(${escHtml(u)})</span>`).join(', ')}</div>`
      : '';
    return head + body + maint;
  }

  function renderModelsPanel(snap) {
    const table = document.getElementById('models-table');
    const meta = document.getElementById('models-meta');
    const note = document.getElementById('models-note');
    if (!table || !meta) return;
    if (!snap) return;

    if (!snap.ok) {
      meta.innerHTML = `<span class="srv-warn">Ollama is not answering: ${escHtml(snap.error || 'no answer')}</span>`;
      table.innerHTML = '';
      if (note) note.textContent = '';
      return;
    }
    const age = snap.checked ? Math.max(0, Math.round((Date.now() - new Date(snap.checked).getTime()) / 1000)) : null;
    meta.innerHTML = `Ollama ${escHtml(snap.version || '(version unknown)')} at <code>${escHtml(snap.url || '')}</code> · ` +
      `${snap.installedCount || 0} installed · ${snap.residentCount || 0} in memory` +
      (age !== null ? ` · checked ${age}s ago` : '') +
      ((snap.warnings || []).length ? `<br><span class="srv-warn">${escHtml(snap.warnings.join('; '))}</span>` : '');

    const models = snap.models || [];
    if (!models.length) {
      table.innerHTML = '<div class="srv-empty">No models reported by Ollama.</div>';
    } else {
      table.innerHTML = models.map(m => {
        const state = m.resident
          ? `<span class="mtag srv-gpu">resident${m.processor ? ' · ' + escHtml(m.processor) : ''}</span>` +
            (m.expiresAt ? ` <span class="mtag">unloads in <span class="srv-eta" data-eta="${escHtml(m.expiresAt)}">${escHtml(fmtEta(m.expiresAt))}</span></span>` : '')
          : `<span class="mtag">${m.installed ? 'installed, not loaded' : 'not installed'}</span>`;
        const action = m.resident
          ? `<button class="btn btn-sm" data-model="${escHtml(m.name)}" onclick="unloadModel(this.dataset.model)">♻️ Unload</button>`
          : '';
        return `<div class="model-row ${m.resident ? 'resident' : ''}" title="${escHtml(modelTitle(m))}">` +
          `<span class="mname">${escHtml(m.name)}</span>` +
          `<span class="mtag">${escHtml((m.roles || []).join(' · ') || 'unconfigured')}</span>` +
          state +
          `<span class="msize">${escHtml(fmtBytes(m.size) || '')}${m.resident && m.sizeVram ? ' · ' + escHtml(fmtBytes(m.sizeVram)) + ' VRAM' : ''}</span>` +
          action +
          '</div>';
      }).join('');
    }
    if (note) {
      const jobs = Object.entries(snap.maintenance || {});
      note.textContent = jobs.length
        ? `Maintenance running: ${jobs.map(([u, op]) => op + ' (' + u + ')').join(', ')}`
        : '';
    }
  }

  function renderServerStatus(snap) {
    serverStatus = snap;
    // One widget per left rail (Memories, Diary, Graph, Live), all filled
    // from the same snapshot. Query by
    // class rather than by id: a duplicated id would be silently dropped from
    // the second, and only some of the rails would ever show a status.
    document.querySelectorAll('.srv-status').forEach(el => { el.innerHTML = statusWidgetHtml(snap); });
    renderModelsPanel(snap);
  }

  // Ticks only the countdowns. Everything else arrives as an event.
  function updateEtas() {
    document.querySelectorAll('.srv-eta[data-eta]').forEach(el => {
      const next = fmtEta(el.getAttribute('data-eta'));
      if (el.textContent !== next) el.textContent = next;
    });
  }

  function initStatusStream() {
    if (statusSource) return;
    try {
      statusSource = new EventSource(`${apiBase}/status/stream`);
    } catch (e) {
      console.warn('[status] SSE unavailable, falling back to polling', e);
      statusSource = null;
    }
    if (statusSource) {
      statusSource.addEventListener('server_status', (e) => {
        try { renderServerStatus(JSON.parse(e.data)); }
        catch (err) { console.warn('[status] bad payload', err); }
      });
      statusSource.onerror = () => {
        // EventSource reconnects on its own. Nothing to do but not pretend the
        // widget is live -- the fallback poll below covers the gap.
        console.warn('[status] stream interrupted, reconnecting');
      };
    }
    // A plain poll, running only while the stream is not open. EventSource
    // retries silently, so without this a proxy that keeps dropping the stream
    // leaves a frozen widget that still looks live.
    statusFallback = setInterval(() => {
      if (statusSource && statusSource.readyState === 1) return;
      api.get('status').then(renderServerStatus).catch(() => {});
    }, 30000);
    setInterval(updateEtas, 1000);
  }

  async function unloadModel(name) {
    if (!confirm(`Unload ${name} from memory?\n\nThe next request that needs it pays a cold load (9-20s).`)) return;
    try {
      const res = await api.post('status/models/unload', { model: name });
      renderServerStatus(res.status);
      toast(`♻️ ${name} unloaded`, 3000);
    } catch (e) { toastApiError(e, `Could not unload ${name}`); }
  }

  async function unloadAllModels() {
    const resident = ((serverStatus && serverStatus.models) || []).filter(m => m.resident);
    if (!resident.length) { toast('Nothing is loaded'); return; }
    if (!confirm(`Unload ${resident.map(m => m.name).join(', ')}?`)) return;
    let failed = 0;
    // Sequential on purpose: each unload is a 200 that the next status push
    // reflects, and firing them together would race the broadcasts and leave
    // the widget showing whichever answer landed last.
    for (const m of resident) {
      try {
        const res = await api.post('status/models/unload', { model: m.name });
        renderServerStatus(res.status);
      } catch (e) { failed++; console.error('[status] unload failed', m.name, e); }
    }
    toast(failed ? `⚠️ ${failed} model(s) could not be unloaded` : '♻️ All models unloaded', failed ? 6000 : 3000);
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
        if (!activeDiaryId) selectDiaryEntry(entry.id);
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

  function switchTab(tab) {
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
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.getElementById('page-' + tab).classList.add('active');
    document.querySelectorAll('.tab-btn').forEach(b => {
      if (b.dataset.tab === tab) b.classList.add('active');
    });
    if (tab === 'memories' && !memories.length) loadMemories();
    if (tab === 'diary' && !diaryEntries.length) loadDiary();
    if (tab === 'graph' && !graphLoaded) loadGraph();
    if (tab === 'clients') loadClients();
    if (tab === 'actions') loadMyActions();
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
  }

  async function loadServiceData() {
    // Entering the tab primes only the panel the admin is actually looking at.
    // Data is the expensive one -- `loadSavepoints` reads the Qdrant snapshot
    // list and reclassify status reads the job -- so priming all three on every
    // entry would do work whose result is thrown away the moment they switch
    // away from it. The models fetch is one snapshot the SSE stream is already
    // pushing to every signed-in user, so it costs nothing extra.
    const panel = serviceTab || 'users';
    if (panel === 'users') loadUsers();
    if (panel === 'data') loadDataPanel();
    if (panel === 'models') api.get('status').then(renderServerStatus).catch(() => {});
  }

  function loadDataPanel() {
    loadReclassifyStatus();
    loadSavepoints();
    if (!duplicateClusters.length) renderDuplicateEmptyState();
  }

  function switchServiceTab(tab) {
    // Guarded, not trusted: this is also reached from a persisted value, and a
    // name matching no panel would clear every panel's `active` class and leave
    // the Service tab blank with no error anywhere.
    if (SERVICE_TABS.indexOf(tab) === -1) {
      console.warn('Unknown service sub-tab "' + tab + '"; falling back to users');
      tab = 'users';
    }
    serviceTab = tab;
    document.querySelectorAll('.service-panel').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('#page-service .mode-toggle button').forEach(b => b.classList.remove('active'));
    const panel = document.getElementById('service-' + tab);
    if (panel) panel.classList.add('active');
    const btn = document.getElementById('svc-tab-' + tab);
    if (btn) btn.classList.add('active');
    if (activeTab === 'service') loadServiceData();
    saveSessionState();
  }

  // ---------------------------------------------------------------- Users ---

  async function loadUsers(opts) {
    const force = !!(opts && opts.force);
    if (usersInFlight) return usersInFlight;
    if (usersLoaded && !force) return Promise.resolve();
    usersInFlight = fetchUsers().finally(() => { usersInFlight = null; });
    return usersInFlight;
  }

  async function fetchUsers() {
    const box = document.getElementById('users-table');
    try {
      const data = await api.get('admin/users');
      usersLoaded = true;
      renderSignupState(data.registration || {});
      renderUsers(data.users || [], data);
    } catch (e) {
      usersLoaded = false;
      if (box) box.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">⚠️ Could not load users${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function renderSignupState(cfg) {
    const el = document.getElementById('signup-state');
    if (!el) return;
    // Read-only on purpose. MEM_REGISTRATION_ENABLED is read once at import, so
    // a toggle here would need a second store of its own and would eventually
    // disagree with the env var the landing page actually renders from.
    const email = cfg.email ? '✅ on' : '⏸️ off';
    const google = cfg.google ? '✅ on' : '⏸️ off';
    el.innerHTML = `<strong>Signup:</strong> email/password ${email} · Google ${google}. `
      + 'Signups are turned on with <code>MEM_REGISTRATION_ENABLED=1</code> in the environment '
      + 'and changing it needs a restart. Minimum password length is '
      + `${cfg.password_hint || '?'} characters.`;
  }

  function renderUsers(users, data) {
    const box = document.getElementById('users-table');
    if (!box) return;
    if (!users.length) {
      box.innerHTML = '<div class="srv-empty">No accounts found.</div>';
      return;
    }
    const rows = users.map(u => {
      const tags = (u.sources || []).map(s => `<span class="tag-badge">${escHtml(s)}</span>`).join('');
      const state = u.is_admin
        ? '<span class="tag-badge">admin</span>'
        : (u.disabled ? '<span class="mtag srv-warn">disabled</span>' : '<span class="mtag">active</span>');
      const verified = u.verified ? '' : ' <span class="mtag srv-warn">unverified</span>';
      // Three different half-worked operations, so three different affordances
      // rather than one boolean. can_manage gates Disable/Enable (a Google-only
      // vault has no credentials row, so it has no disabled_at to set and the
      // route would 404), can_delete gates Delete, and manage_note says which
      // of the two reasons applies -- an operator looking at a row with no
      // buttons is owed the reason, not just the absence.
      const suspend = u.can_manage
        ? (u.disabled
            ? `<button class="btn btn-sm" onclick="enableUser('${escHtml(u.user_id)}')">✅ Enable</button>`
            : `<button class="btn btn-sm" onclick="disableUser('${escHtml(u.user_id)}')">⏸️ Disable</button>`)
        : `<span style="font-size:.78rem; color:var(--muted);">${escHtml(u.manage_note || 'not suspendable')}</span>`;
      const remove = u.can_delete
        ? ` <button class="btn btn-sm btn-danger" onclick="deleteUser('${escHtml(u.user_id)}')">🗑️ Delete</button>`
        : '';
      const actions = suspend + remove;
      return `<tr>
        <td style="font-weight:600;">${escHtml(u.user_id)} ${state}${verified}</td>
        <td>${tags}</td>
        <td>${escHtml(u.email || '—')}</td>
        <td style="white-space:nowrap;">${u.created_at ? escHtml(humanStamp(new Date(u.created_at * 1000).toISOString())) : '—'}</td>
        <td style="text-align:right;">${actions}</td>
      </tr>`;
    }).join('');
    const ht = (data && data.htpasswd_path)
      ? `<p style="font-size:.8rem; color:var(--muted); margin-top:.75rem;">Accounts found in <code>${escHtml(data.htpasswd_path)}</code> are listed but not editable — the app cannot write that file.</p>`
      : '';
    box.innerHTML = `<table style="width:100%; border-collapse:collapse; font-size:.85rem;">
        <thead><tr style="text-align:left; border-bottom:1px solid var(--border);">
          <th style="padding:.4rem .5rem;">Account</th>
          <th style="padding:.4rem .5rem;">Sources</th>
          <th style="padding:.4rem .5rem;">Email</th>
          <th style="padding:.4rem .5rem;">Created</th>
          <th style="padding:.4rem .5rem;"></th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>` + ht;
  }

  async function disableUser(name) {
    if (!confirm(`Disable ${name}?\n\nThey will not be able to sign in or use their access keys. Their vault stays exactly where it is, and Enable puts it back.`)) return;
    try {
      await api.post(`admin/users/${encodeURIComponent(name)}/disable`, {});
      toast(`⏸️ ${name} disabled`, 3000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not disable ${name}`); }
  }

  async function enableUser(name) {
    try {
      await api.post(`admin/users/${encodeURIComponent(name)}/enable`, {});
      toast(`✅ ${name} enabled`, 3000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not enable ${name}`); }
  }

  async function deleteUser(name) {
    // Two confirmations, because this is the one irreversible button in the
    // app: the account goes, every credential goes with it, and nothing comes
    // back. The second names what is deliberately NOT removed, since "delete"
    // on an account holding a vault is otherwise a fair thing to read as
    // "delete the vault too".
    if (!confirm(`Delete ${name} FOREVER?\n\nThis removes their account, their Google link, every access key and every browser session.\n\nIt cannot be undone.`)) return;
    if (!confirm(`Last confirmation: delete ${name}? Their records stay in the vault, but the account will not exist afterwards.`)) return;
    try {
      const res = await api.delete(`admin/users/${encodeURIComponent(name)}`);
      const r = res.removed || {};
      const what = [];
      if (r.credentials) what.push('account');
      if (r.access_keys) what.push(r.access_keys + ' key(s)');
      if (r.sessions) what.push(r.sessions + ' session(s)');
      toast(`🗑️ ${name} deleted${what.length ? ' — ' + what.join(', ') : ''}`, 6000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not delete ${name}`); }
  }

  // ---------------------------------------------------------- Consistency ---

  async function runConsistency() {
    const btn = document.getElementById('consistency-btn');
    const status = document.getElementById('consistency-status');
    if (btn) btn.disabled = true;
    if (status) status.textContent = 'Checking the graph against the vector index…';
    try {
      renderConsistency(await api.get('admin/consistency'));
    } catch (e) {
      if (status) status.textContent = '';
      toastApiError(e, 'The consistency check failed');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderConsistency(res) {
    const status = document.getElementById('consistency-status');
    const box = document.getElementById('consistency-issues');
    if (!status || !box) return;
    const all = [].concat((res.facts || {}).issues || [], (res.diary || {}).issues || []);
    const skipped = (res.facts || {}).skipped || (res.diary || {}).skipped;
    if (!all.length) {
      // A skipped run is not a clean run. Saying "the stores agree" after a
      // check that never reached the database is the one answer here that
      // would be a lie, so the skip is named instead.
      status.textContent = skipped
        ? 'The database was unavailable — nothing was checked.'
        : '✅ The graph and the vector index agree.';
      box.innerHTML = '';
      return;
    }
    status.textContent = `⚠️ ${all.length} discrepancy(ies) found. Repair fixes the ones that have an automatic fix.`;
    box.innerHTML = all.map(i =>
      '<div style="display:flex; gap:.6rem; align-items:baseline; padding:.45rem .6rem; margin-bottom:.3rem; border:1px solid var(--border); border-radius:6px; font-size:.82rem;">'
      + `<span class="mtag" style="white-space:nowrap;">${escHtml(i.kind || 'issue')}</span>`
      + `<span>${i.user ? `<strong>${escHtml(i.user)}</strong> — ` : ''}${escHtml(i.detail || '')}</span>`
      + '</div>').join('');
  }

  async function runRepair() {
    const btn = document.getElementById('repair-btn');
    const status = document.getElementById('consistency-status');
    if (!confirm('Repair the vault?\n\nThis re-embeds records that have no vector, deletes vector points with no record behind them, fills in missing diary titles and timestamps, and prunes links that cross between vaults.\n\nRun the check first if you have not — this is the expensive one.')) return;
    if (btn) btn.disabled = true;
    if (status) status.textContent = 'Repairing…';
    try {
      const res = await api.post('admin/repair', {});
      const o = res.orphans || {}, d = res.diary || {};
      status.textContent = '✅ Repair complete — '
        + `${o.deleted || 0} orphan point(s) deleted, `
        + `${o.reembedded || 0} record(s) re-embedded, `
        + `${o.pruned_links || 0} dangling link(s) pruned, `
        + `${d.titled || 0} diary title(s) filled in, `
        + `${d.dated || 0} timestamp(s) filled in.`;
      toast('🔧 Repair complete', 5000);
      if (o.deleted || o.reembedded) {
        // The repair wrote vectors and deleted points, so anything cached from
        // before it may now be wrong. Same reason a restore clears everything.
        memories = []; diaryEntries = []; clientListCache = []; clientActiveMap = {}; graphLoaded = false;
        await Promise.allSettled([loadMemories(), loadClients(), loadDiary()]);
      }
    } catch (e) {
      if (status) status.textContent = '';
      toastApiError(e, 'The repair failed');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadWhoami() {
    try { const info = await api.get('whoami'); document.getElementById('user-badge').textContent = '👤 ' + info.user; } catch(_) {}
  }

  function renderClientFilterSelect() {
    // Alias kept so all existing callers still work; rebuilds the custom dropdown.
    _cfRenderPanel();
    _cfUpdateBtn();
  }

  function _cfUpdateBtn() {
    const btn = document.getElementById('cf-btn');
    if (!btn) return;
    if (clientFilter === 'all')    { btn.textContent = 'All clients'; btn.title = ''; }
    else if (clientFilter === 'active') { btn.textContent = 'Active only'; btn.title = ''; }
    else if (clientFilter === 'unassigned') { btn.textContent = 'Unassigned'; btn.title = 'Records with no client'; }
    else {
      const c = clientListCache.find(x => x.id === clientFilter);
      const cName = c ? c.name : clientFilter;
      if (contextFilter) {
        const ctx = (c && c.contexts || []).find(x => x.id === contextFilter);
        btn.textContent = cName + ' › ' + (ctx ? ctx.name : contextFilter);
        btn.title = cName + ' › ' + (ctx ? ctx.name : contextFilter);
      } else {
        btn.textContent = (c && c.effectiveActive !== false ? '🟢 ' : '⚪ ') + cName;
        btn.title = cName;
      }
    }
    // Re-append the caret (textContent wipes it, so we use innerHTML carefully)
    btn.innerHTML = btn.textContent + ' <span style="font-size:.7rem;opacity:.7;">▾</span>';
    // The bar states the scope independently of the label. The label carries
    // the client's name, so "which scope am I in" should not depend on
    // remembering that the default reads "All clients".
    const bar = document.getElementById('cf-bar') || btn.closest('.cf-bar');
    const clearBtn = document.getElementById('cf-clear');
    const active = clientFilter !== 'all';
    if (bar) bar.classList.toggle('is-active', active);
    if (clearBtn) clearBtn.hidden = !active;
  }

  async function _cfClear(ev) {
    // Separate from the panel so the click that clears a scope cannot also
    // land on whatever the panel was about to open underneath it.
    if (ev) { ev.stopPropagation(); ev.preventDefault(); }
    _cfClose();
    await _cfApply('all', null);
  }

  function _cfRenderPanel() {
    const panel = document.getElementById('cf-panel');
    if (!panel) return;
    let html = '';
    const addItem = (val, ctxVal, label, isActive, indent) => {
      const cls = 'cf-' + (indent ? 'ctx' : 'item') + (isActive ? ' active' : '');
      html += `<div class="${cls}" data-val="${escHtml(val)}" data-ctx="${escHtml(ctxVal||'')}">${escHtml(label)}</div>`;
    };
    addItem('all',    '', 'All clients',         clientFilter === 'all', false);
    addItem('active', '', 'Active clients only',  clientFilter === 'active', false);
    // "Active clients only" is not this. That keeps everything except
    // known-inactive clients, and a record with no client passes it, so
    // unclassified items are mixed in with the classified ones. This is the
    // only view that isolates them.
    addItem('unassigned', '', 'Unassigned (no client)', clientFilter === 'unassigned', false);
    if (clientListCache.length) {
      html += '<div class="cf-separator"></div>';
      for (const c of clientListCache) {
        const isClientActive = c.effectiveActive !== false;
        const clientSelected = clientFilter === c.id && !contextFilter;
        addItem(c.id, '', (isClientActive ? '🟢 ' : '⚪ ') + c.name + (c.crossClient ? ' [cross]' : ''), clientSelected, false);
        for (const ctx of (c.contexts || [])) {
          const ctxSelected = clientFilter === c.id && contextFilter === ctx.id;
          addItem(c.id, ctx.id, '📁 ' + ctx.name, ctxSelected, true);
        }
      }
    }
    panel.innerHTML = html;
    panel.querySelectorAll('.cf-item, .cf-ctx').forEach(el => {
      el.addEventListener('click', e => {
        e.stopPropagation();
        _cfClose();
        _cfApply(el.dataset.val, el.dataset.ctx || null);
      });
    });
  }

  function _cfToggle(e) {
    e.stopPropagation();
    const panel = document.getElementById('cf-panel');
    const btn   = document.getElementById('cf-btn');
    const isOpen = panel.classList.contains('open');
    if (isOpen) {
      _cfClose();
    } else {
      _cfRenderPanel();
      panel.classList.add('open');
      btn.classList.add('open');
      setTimeout(() => document.addEventListener('click', _cfClose, { capture: true }), 0);
    }
  }

  function _cfClose() {
    const panel = document.getElementById('cf-panel');
    const btn   = document.getElementById('cf-btn');
    if (panel) panel.classList.remove('open');
    if (btn)   btn.classList.remove('open');
    document.removeEventListener('click', _cfClose, { capture: true });
  }

  async function _cfApply(newClientFilter, newContextFilter) {
    clientFilter   = newClientFilter;
    contextFilter  = newContextFilter || null;
    hideInactiveClients = clientFilter === 'active';  // back-compat
    // A letter the new scope has no record for would filter the list to
    // nothing. The user changed scope, not the letter, so an empty result is
    // never what they asked for — and it is indistinguishable from the filter
    // being broken.
    if (activeLetterFilter !== null && !memories.some(m => memPassesScope(m) &&
        ((m.name || m.text || '').trim()[0] || '').toUpperCase() === activeLetterFilter)) {
      activeLetterFilter = null;
    }
    _cfUpdateBtn();
    renderMemories();
    renderCategorySidebar();
    // The graph rail's chip counts are scoped through the same predicate; a
    // scope change must re-render it or the chips keep advertising totals the
    // new scope cannot reach -- the same staleness the canvas reload below
    // fixes for the nodes themselves.
    renderGraphCategorySidebar();
    // The alphabet row is derived from the same scope predicate as the list, so
    // it has to be re-rendered here or it keeps advertising letters the new
    // scope has no records for — and a letter that filters to nothing reads as
    // a letter that does not work.
    renderAlphabetFilter();
    renderDiaryMonthPager();
    renderDiarySidebar();
    // The graph is a separate fetch, and it used to be left alone here: pick a
    // client while the Graph tab is open and the canvas kept showing the
    // previous scope until the tab was revisited, which is indistinguishable
    // from the filter not working.
    if (activeTab === 'graph') loadGraph();
    // The actions table is a separate fetch too, and it is scoped by the same
    // filter: leaving it alone means picking a client while the Actions tab is
    // open keeps the previous scope until the tab is revisited, which reads as
    // the filter not working.
    if (activeTab === 'actions') loadMyActions();
    saveSessionState();
  }

  async function onClientFilterChange(value) {
    // Legacy shim — still used by any remaining callers
    await _cfApply(value, null);
  }

  async function toggleHideInactive() {
    // Legacy shim — kept in case anything still calls it
    clientFilter = clientFilter === 'active' ? 'all' : 'active';
    hideInactiveClients = clientFilter === 'active';
    renderClientFilterSelect();
    renderMemories();
    renderCategorySidebar();
    saveSessionState();
  }


  async function loadClients() {
    const el = document.getElementById('client-list');
    if (!el) return;
    try {
      const clients = await api.get('clients');
      clientActiveMap = {};
      clients.forEach(c => { clientActiveMap[c.id] = c.effectiveActive !== false; });
      clientListCache = clients;
      renderClientFilterSelect();
      if (!clients.length) {
        el.innerHTML = '<p class="empty">No clients yet — add one above or they are created automatically from meeting transcriptions.</p>';
        return;
      }
      el.innerHTML = clients.map(c => _renderClientCard(c)).join('');
    } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load clients.</p>'; }
  }

  function _renderClientCard(c) {
    const on = c.effectiveActive !== false;
    const pinned = c.statusPinned ? ' 📌' : '';
    const sharedBadge = c.shared ? ` <span title="Shared by ${escHtml(c.owner || '')}" style="font-size:.75rem;color:var(--muted);">🔗 shared by ${escHtml(c.owner || '')} (${escHtml(c.permission || 'read')})</span>` : '';
    const ctxRows = (c.contexts || []).map(x => {
      const xon = x.effectiveActive !== false;
      const xpinned = x.statusPinned ? ' 📌' : '';
      const xshared = x.shared ? ` <span title="Shared by ${escHtml(x.owner || '')}" style="font-size:.75rem;color:var(--muted);">🔗 shared (${escHtml(x.permission || 'read')})</span>` : '';
      const xactions = x.shared ? '' : `
          <button class="btn btn-sm btn-ghost" onclick="toggleContext('${x.id}', ${xon ? 'false' : 'true'})">${xon ? 'Deactivate' : 'Activate'}</button>
          <button class="btn btn-sm btn-ghost" onclick="renameContext('${x.id}')">✏️ Rename</button>
          <button class="btn btn-sm btn-danger" onclick="deleteContext('${x.id}')">🗑️</button>`;
      const xshare = (x.shared || !SHARING_ENABLED) ? '' : `<button class="btn btn-sm btn-ghost" onclick="openShareDialog('context','${x.id}','${escHtml(x.name)}')">🔗 Share</button>`;
      return `
      <div class="scope-card" style="margin:.3rem 0 0 1.2rem;">
        <div class="scope-card-header" onclick="toggleScopeItems('ctx-${x.id}', 'context', '${x.id}')">
          <span class="scope-card-name" style="font-size:.83rem;">${xon ? '🟢' : '⚪'} ${escHtml(x.name)}${xpinned}${xshared}</span>
          <div class="scope-card-actions" onclick="event.stopPropagation()">
            ${xshare}${xactions}
          </div>
        </div>
        <div class="scope-items-panel" id="scope-items-ctx-${x.id}"></div>
      </div>`;
    }).join('');
    // Add-project row, inside the card that owns the client. A shared client is
    // somebody else's — creating a project under it would write into their
    // vault and the server refuses it — so the row goes with the other gated
    // controls. The input id carries the client id so two cards never share one.
    const addProject = c.shared ? '' : `
      <div style="display:flex;gap:.4rem;margin:.45rem 0 0 1.2rem;">
        <input id="new-project-name-${c.id}" type="text" placeholder="New project name…" style="flex:1;min-width:0;font-size:.82rem;" onkeydown="if(event.key==='Enter') createProjectFor('${c.id}')">
        <button class="btn btn-sm btn-ghost" onclick="createProjectFor('${c.id}')">＋ Project</button>
      </div>`;
    const clientActions = c.shared ? '' : `
          <button class="btn btn-sm btn-ghost" onclick="toggleClient('${c.id}', ${on ? 'false' : 'true'})">${on ? 'Deactivate' : 'Activate'}</button>
          <button class="btn btn-sm btn-ghost" onclick="toggleCrossClient('${c.id}', ${c.crossClient ? 'false' : 'true'})" title="Toggle cross-client flag">${c.crossClient ? 'Un-cross' : 'Cross-client'}</button>
          <button class="btn btn-sm btn-ghost" onclick="openClientCorrections('${c.id}')" title="Find and replace this client's recurring mishears">📖 Corrections</button>
          <button class="btn btn-sm btn-ghost" onclick="renameClient('${c.id}')">✏️ Rename</button>
          <button class="btn btn-sm btn-danger" onclick="deleteClient('${c.id}')">🗑️</button>
          ${SHARING_ENABLED ? `<button class="btn btn-sm btn-ghost" onclick="openShareDialog('client','${c.id}','${escHtml(c.name)}')">🔗 Share</button>` : ''}`;
    return `<div class="scope-card">
      <div class="scope-card-header" onclick="toggleScopeItems('cli-${c.id}', 'client', '${c.id}')">
        <span class="scope-card-name">${on ? '🟢' : '⚪'} ${escHtml(c.name)}${pinned}${c.crossClient ? ' <span title="Cross-client" style="font-size:.75rem;color:var(--muted);">[cross]</span>' : ''}${sharedBadge}</span>
        <div class="scope-card-actions" onclick="event.stopPropagation()">
          ${clientActions}
        </div>
      </div>
      <div class="scope-items-panel" id="scope-items-cli-${c.id}"></div>
      ${ctxRows}${addProject}
    </div>`;
  }

  async function loadAudit() {
    const el = document.getElementById('audit-log');
    if (!el) return;
    try {
      const r = await api.get('audit?limit=100');
      const rows = (r && r.audit) ? r.audit : (Array.isArray(r) ? r : []);
      if (!rows.length) { el.innerHTML = '<p class="empty">No audit entries.</p>'; return; }
      el.innerHTML = rows.map(x => `<div>${escHtml(x.ts||'')} · ${escHtml(x.actor_user_id||'')} · ${escHtml(x.action||'')} · ${escHtml(x.target_type||'')}:${escHtml(x.target_id||'')} ${x.shared?'(shared)':''}</div>`).join('');
    } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load.</p>'; }
  }

  // The grant rows are the raw `audit` store rows, which are snake_case
  // (`target_type`, `target_id`, `owner_user_id`, `permission`). Reading them
  // as `targetType`/`targetId` rendered "undefined undefined" for every row,
  // which is a panel that looks empty — the exact complaint this replaces.
  // Names come from clientListCache, which already carries the shared entries
  // with their nested contexts, so a grantee sees "ACME / Secret Project"
  // rather than a uuid they cannot act on.
  function _sharedTargetName(targetType, targetId) {
    for (const c of (clientListCache || [])) {
      if (targetType === 'client' && c.id === targetId) return c.name || targetId;
      for (const x of (c.contexts || [])) {
        if (targetType === 'context' && x.id === targetId) return (c.name || '') + ' / ' + (x.name || targetId);
      }
    }
    return targetId;
  }

  async function loadSharedWithMe() {
    const el = document.getElementById('shared-with-me');
    if (!el) return;
    try {
      // The names come from clientListCache, and init() fires this alongside
      // loadClients() — so without this the panel can resolve first and fall
      // back to raw ids for every row. One extra await, and a failed client
      // load degrades to ids rather than to an empty panel.
      if (!clientListCache.length) await loadClients();
      const r = await api.get('share/mine');
      const grants = (r && r.grants) ? r.grants : (Array.isArray(r) ? r : []);
      if (!grants.length) { el.innerHTML = '<p class="empty">Nothing shared with you.</p>'; return; }
      el.innerHTML = grants.map(g => {
        const name = _sharedTargetName(g.target_type, g.target_id);
        const perm = g.permission === 'write' ? 'read &amp; write' : 'read only';
        return `<div class="scope-card" style="margin:.3rem 0;">
          <span>${g.target_type === 'context' ? '📁' : '🏢'} ${escHtml(name)} — shared by ${escHtml(g.owner_user_id || '')} (${perm})</span>
        </div>`;
      }).join('');
    } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load.</p>'; }
  }

  // A brief is a document, not a panel, so it gets a modal rather than a row.
  // It is also a read the server may take seconds over on a cold model, which
  // is why the modal opens with the plain heading already in it: a modal that
  // appears to do nothing for ten seconds gets closed and reported as broken.
  // The brief is a job now, so the modal also tracks which scope it is showing
  // and updates its status line from the job's SSE events.
  let briefJobScope = null;  // {type, id, jobId} while a brief modal is open

  function _closeScopeBrief() {
    briefJobScope = null;
    const el = document.getElementById('scope-brief-modal');
    if (el) el.remove();
  }

  function setBriefStatus(phase, detail) {
    const el = document.getElementById('scope-brief-status');
    if (el) el.textContent = briefPhaseLabel(phase, detail);
  }

  function briefPhaseLabel(phase, detail) {
    switch (phase) {
      case 'gathering': return 'Processing events and facts…';
      case 'writing': return 'Writing the brief…';
      case 'waiting': return 'Waiting for the recording to finish…';
      case 'looking_up': return 'Performing lookups…' + (detail ? ` (${detail})` : '');
      case 'continuing': return 'Continuing…';
      default: return '';
    }
  }

  function briefUrl(type, id) {
    return type === 'client'
      ? 'clients/' + encodeURIComponent(id) + '/brief'
      : 'contexts/' + encodeURIComponent(id) + '/brief';
  }

  function renderBriefResult(data) {
    setBriefStatus('', '');
    const body = document.getElementById('scope-brief-body');
    if (!body) return;
    let html = marked.parse((data && data.markdown) || '');
    // The server says when it served the unpolished form. Saying so is the
    // difference between "this is what my notes amount to" and "the product
    // is broken", and the reader is usually about to walk into a room.
    if (data && data.degraded) {
      html = '<p style="color:var(--muted);font-size:.78rem;">Model unavailable — this is the plain brief.</p>' + html;
    }
    body.innerHTML = html;
  }

  function onBriefJobEvent(data) {
    if (!briefJobScope || !data || !data.jobId) return;
    if (data.kind !== briefJobScope.type) return;
    const scopeId = data.scopeId ||
      (data.kind === 'context' ? data.contextId : data.clientId);
    if (scopeId !== briefJobScope.id) return;
    // The first event may beat the POST response, so a null id accepts it.
    if (briefJobScope.jobId && data.jobId !== briefJobScope.jobId) return;
    setBriefStatus(data.phase, data.detail);
    if (data.status === 'done') {
      renderBriefResult(data.result || data);
    } else if (data.status === 'error') {
      const body = document.getElementById('scope-brief-body');
      if (body) body.textContent = data.error || 'The brief failed.';
      setBriefStatus('', '');
    }
  }

  async function resyncBrief() {
    const scope = briefJobScope;
    if (!scope) return;
    try {
      const data = await api.get(briefUrl(scope.type, scope.id));
      if (briefJobScope !== scope) return;  // closed or reopened meanwhile
      if (data && data.markdown !== undefined) {
        renderBriefResult(data);
      } else if (data && data.jobId) {
        scope.jobId = data.jobId;
        setBriefStatus(data.phase, data.detail);
      }
    } catch (err) {
      // A reconnect can miss the terminal event, but a 404 means neither a
      // cached brief nor a job exists any more: reopen, which starts fresh
      // (the POST answers from the cache if the brief did finish). Any other
      // error is ignored -- a flaky stream is no reason to wipe the modal.
      if (err && err.status === 404 && briefJobScope === scope) {
        showScopeBrief(scope.type, scope.id);
      }
    }
  }

  async function showScopeBrief(type, id) {
    _closeScopeBrief();
    const overlay = document.createElement('div');
    overlay.id = 'scope-brief-modal';
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:2000;display:flex;align-items:center;justify-content:center;';
    overlay.innerHTML = `
      <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;
                  padding:1.5rem 2rem;min-width:340px;max-width:820px;width:94%;max-height:90vh;
                  display:flex;flex-direction:column;box-shadow:0 8px 32px rgba(0,0,0,.3);">
        <div style="font-weight:700;font-size:1rem;margin-bottom:1rem;">📋 Brief</div>
        <div id="scope-brief-status" style="font-size:.8rem;color:var(--muted);margin-bottom:.6rem;"></div>
        <div id="scope-brief-body" class="markdown-body"
             style="font-size:.875rem;overflow-y:auto;min-height:0;flex:1;"></div>
        <div style="margin-top:1.2rem;display:flex;gap:.5rem;justify-content:flex-end;">
          <button class="btn btn-ghost btn-sm" onclick="_closeScopeBrief()">Close</button>
        </div>
      </div>`;
    overlay.addEventListener('click', e => { if (e.target === overlay) _closeScopeBrief(); });
    document.body.appendChild(overlay);

    briefJobScope = { type: type, id: id, jobId: null };
    const scope = briefJobScope;
    const url = briefUrl(type, id);
    try {
      // POST starts the job (202) or answers a fresh cache (200). api.post
      // parses both the same way, so the payload decides which one it was.
      const data = await api.post(url, {});
      if (briefJobScope !== scope) return;  // closed or reopened meanwhile
      if (data && data.markdown !== undefined) {
        renderBriefResult(data);
      } else if (data && data.jobId) {
        scope.jobId = data.jobId;
        setBriefStatus(data.phase, data.detail);
      }
    } catch (err) {
      if (briefJobScope !== scope) return;
      const status = document.getElementById('scope-brief-status');
      if (status) status.textContent =
        '⚠️ Could not build the brief: ' + (err && err.detail ? err.detail : err);
    }
  }

  async function toggleScopeItems(panelKey, type, id) {
    const panel = document.getElementById('scope-items-' + panelKey);
    if (!panel) return;
    if (panel.classList.contains('open')) { panel.classList.remove('open'); return; }
    panel.classList.add('open');
    if (panel.dataset.loaded) return;   // already fetched
    panel.innerHTML = '<p style="padding:.4rem;font-size:.8rem;color:var(--muted);">Loading…</p>';
    try {
      const data = type === 'client'
        ? await api.get('clients/' + id + '/items')
        : await api.get('contexts/' + id + '/items');
      panel.dataset.loaded = '1';
      let actions = [];
      try {
        const params = type === 'client'
          ? 'clientId=' + encodeURIComponent(id)
          : 'contextId=' + encodeURIComponent(id);
        const ai = await api.get('action-items?' + params + '&status=open');
        actions = (ai && ai.items) || [];
      } catch(e) { actions = []; }
      let roster = null;
      try {
        roster = type === 'client'
          ? await api.get('clients/' + id + '/roster')
          : await api.get('contexts/' + id + '/roster');
      } catch(e) { roster = null; }
      // The decision log is the one block that answers "why is this the way it
      // is" rather than "what is outstanding", so it is read alongside the
      // commitments rather than instead of them. Superseded rows are included
      // on purpose: the history is the point.
      let decisions = [];
      try {
        const dparams = type === 'client'
          ? 'clientId=' + encodeURIComponent(id)
          : 'contextId=' + encodeURIComponent(id);
        const dj = await api.get('decisions?' + dparams);
        decisions = (dj && dj.items) || [];
      } catch(e) { decisions = []; }
      // The timeline is the only block that answers "where did this get to?"
      // rather than "where does it stand": it merges the meetings, the
      // decisions taken in them, the commitments that closed and the records
      // added into one stream, so a sequence is visible without opening six
      // records. It reads scope from the edges server-side, which is why it
      // shares the same clientId/contextId parameters as everything else.
      let timeline = null;
      try {
        timeline = type === 'client'
          ? await api.get('clients/' + id + '/timeline')
          : await api.get('contexts/' + id + '/timeline');
      } catch(e) { timeline = null; }
      // Artifacts are the thing the client actually received. The register only
      // adds and updates, so a re-saved entry that stops naming one does not
      // un-ship it -- which is why this list is not derived from the entry.
      let deliverables = [];
      try {
        const gparams = type === 'client'
          ? 'clientId=' + encodeURIComponent(id)
          : 'contextId=' + encodeURIComponent(id);
        const gj = await api.get('deliverables?' + gparams);
        deliverables = (gj && gj.items) || [];
      } catch(e) { deliverables = []; }
      // The brief is offered on every panel, including one with no items --
      // an engagement with nothing recorded is exactly when a person wants to
      // read the gap list before walking in.
      const briefHtml = `<div style="padding:.35rem .4rem;border-bottom:1px solid var(--border);">`
        + `<button class="btn btn-sm btn-ghost" style="padding:.15rem .5rem;font-size:.72rem;"`
        + ` onclick="event.stopPropagation(); showScopeBrief('${type}', '${id}')">📋 Brief</button></div>`;
      const rosterRows = (roster && roster.rows) || [];
      const quietCount = (roster && roster.stale ? roster.stale.length : 0);
      const tlEvents = (timeline && timeline.events) || [];
      // An empty register is a state with a known remedy, so each one says what
      // to write rather than rendering nothing. A blank tab and a broken tab
      // look identical otherwise, and the reader's only move is to reload.
      const scopeEmpty = (text) => `<p class="scope-empty">${text}</p>`;
      const rosterHtml = rosterRows.length
        ? `<div class="markdown-body" style="font-size:.76rem;">${marked.parse(roster.markdown || '')}</div>`
        : scopeEmpty('Nobody is linked to this scope yet. Names mentioned in a diary entry are linked here automatically.');
      const decisionsHtml = decisions.length
        ? `<div style="font-size:.76rem;">`
          + decisions.map(d => {
              const who = d.decider ? ' &mdash; <strong>' + escHtml(d.decider) + '</strong>' : '';
              const when = d.decidedAt ? ' &middot; ' + escHtml(String(d.decidedAt).slice(0,10)) : '';
              const mark = d.superseded
                ? ' <span style="color:var(--muted);text-decoration:line-through;">(superseded)</span>'
                : (d.status && d.status !== 'active' ? ' <span style="color:var(--muted);">(' + escHtml(d.status) + ')</span>' : '');
              return `<div style="padding:.15rem 0;">&bull; ${escHtml(d.text || '')}${who}${when}${mark}</div>`;
            }).join('')
          + `</div>`
        : scopeEmpty('No decisions recorded. Write <code>## Decisions</code> in a diary entry, one per bullet.');
      // A month group per heading, newest first, undated last. The nested
      // decision lines are the reason this block exists: a decision shown under
      // the meeting that took it is history, while the same rows sorted by
      // decision date are a register -- and the register already exists above.
      const timelineHtml = tlEvents.length
        ? `<div style="font-size:.76rem;">`
          + (timeline.note ? `<div style="color:var(--muted);margin-bottom:.3rem;">${escHtml(timeline.note)}</div>` : '')
          + ((timeline.months) || []).map(g => {
              const rows = (g.events || []).map(ev => {
                const when = String(ev.at || '').slice(0, 10);
                const inner = (ev.decisions || []).map(d =>
                  `<div style="margin-left:.9rem;color:var(--muted);">decided: ${escHtml(d.title || '')}`
                  + `${d.decider ? ' &mdash; ' + escHtml(d.decider) : ''}</div>`
                ).join('');
                const tail = ev.kind === 'decision' && ev.status && ev.status !== 'active'
                  ? ` <span style="color:var(--muted);">(${escHtml(ev.status)})</span>` : '';
                return `<div style="padding:.1rem 0;">&bull; ${escHtml(when)} &mdash; ${escHtml(ev.title || '(untitled)')}`
                  + ` <span style="color:var(--muted);">(${escHtml(ev.kind || 'entry')})</span>${tail}</div>` + inner;
              }).join('');
              return `<div style="margin-top:.35rem;"><strong>${escHtml(g.label || 'Undated')}</strong>${rows}</div>`;
            }).join('')
          + `</div>`
        : scopeEmpty('No timeline yet. Every diary entry saved under this scope becomes a line here.');
      const deliverableHtml = deliverables.length
        ? `<div style="padding:.3rem 0 .1rem;">` + deliverables.map(d => {
              const when = (d.deliveredAt || '').slice(0, 10);
              const status = d.statusLabel || d.status || 'draft';
              const tone = status === 'approved' ? 'var(--ok,#2e7d32)'
                : status === 'sent' ? 'var(--muted)' : 'var(--warn,#b26a00)';
              return `<div style="padding:.1rem 0;">&bull; ${escHtml(when || 'undated')} &mdash; `
                + `${escHtml(d.name || '(untitled)')} `
                + `<span style="color:var(--muted);">(${escHtml(d.kind || 'other')})</span> `
                + `<span style="color:${tone};font-size:.72rem;">${escHtml(status)}</span></div>`;
            }).join('') + `</div>`
        : scopeEmpty('No artifacts registered. Write <code>## Deliverables</code> in a diary entry, one per bullet.');
      const actionsHtml = actions.length
        ? renderActionRows(actions, {})
        : scopeEmpty('No open commitments. Write <code>## Actions</code> in a diary entry, one bullet per commitment.');
      // Six questions about one engagement, and the old shape was six stacked
      // collapsible blocks: the one a reader wanted sat below the fold of the
      // one they did not, and every count was collapsed. The switcher states
      // the counts up front and puts one answer in front of the reader.
      const tabs = [
        { key: 'overview',     label: 'Overview' },
        { key: 'timeline',     label: 'Timeline (' + tlEvents.length + ')' },
        { key: 'actions',      label: 'Actions (' + actions.length + ')' },
        { key: 'decisions',    label: 'Decisions (' + decisions.length + ')' },
        { key: 'roster',       label: 'Roster (' + rosterRows.length + ')' },
        { key: 'deliverables', label: 'Deliverables (' + deliverables.length + ')' },
      ];
      const tabBar = `<div class="scope-tabs" role="tablist">`
        + tabs.map(t => `<button type="button" class="scope-tab" role="tab" data-scope-tab="${t.key}"`
          + ` aria-selected="false" onclick="event.stopPropagation(); _switchScopeTab('${panelKey}', '${t.key}')">${t.label}</button>`).join('')
        + `</div>`;
      const panes = {
        timeline: timelineHtml,
        actions: actionsHtml,
        decisions: decisionsHtml,
        roster: rosterHtml,
        deliverables: deliverableHtml,
      };
      const rows = [];
      (data.facts || []).forEach(f => rows.push({kind:'fact', id: f.id, name: f.name, cat: f.category}));
      (data.diary || []).forEach(d => rows.push({kind:'diary', id: d.id, name: d.name, ts: d.timestamp}));
      const rowsHtml = rows.map(r => {
        if (r.kind === 'fact') {
          // The ✏️ is withheld on a record the caller may read but not write.
          // The row carries `readOnly` only on a shared panel, so an own panel
          // is unchanged; the server refuses the write either way.
          const editBtn = r.readOnly ? '' : `<button class="btn btn-sm btn-ghost" style="padding:.1rem .4rem;font-size:.7rem;" onclick="event.stopPropagation(); startFactEditById('${r.id}')">✏️</button>`;
          return `<div class="scope-item-row" onclick="showFactInMemories('${r.id}')">
            <span class="scope-item-type">${escHtml(r.cat || 'Fact')}</span>
            <span class="scope-item-name">${escHtml(r.name || 'Unnamed')}</span>
            ${editBtn}
          </div>`;
        } else {
          const label = r.ts ? r.ts.slice(0,10) : '';
          return `<div class="scope-item-row" onclick="goToDiaryDate('${label}')">
            <span class="scope-item-type">Diary</span>
            <span class="scope-item-name">${escHtml(r.name || label)}</span>
            <span style="font-size:.72rem;color:var(--muted);flex-shrink:0;">${label}</span>
          </div>`;
        }
      }).join('');
      panes.overview = briefHtml + (rows.length
        ? rowsHtml
        : scopeEmpty('No items linked yet. Facts and diary entries filed under this scope appear here.'));
      panel.innerHTML = tabBar + `<div class="scope-panes">`
        + tabs.map(t => `<div class="scope-pane" data-scope-pane="${t.key}" style="display:none;">${panes[t.key]}</div>`).join('')
        + `</div>`;
      _switchScopeTab(panelKey, 'overview');
    } catch(e) { panel.innerHTML = '<p style="padding:.4rem;font-size:.8rem;color:var(--muted);">⚠️ Could not load items.</p>'; }
  }

  /* One pill per question, one pane visible at a time. The panel is a fixed
     height in the client drawer, so stacking six answers made the one a reader
     wanted unreachable without scrolling past the other five. */
  function _switchScopeTab(panelKey, tab) {
    const panel = document.getElementById('scope-items-' + panelKey);
    if (!panel) return;
    panel.querySelectorAll('.scope-tab').forEach(b => {
      const on = b.dataset.scopeTab === tab;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    panel.querySelectorAll('.scope-pane').forEach(p => {
      p.style.display = (p.dataset.scopePane === tab) ? '' : 'none';
    });
  }

  // Commitments. The register is filled by the diary save path; this is the
  // surface that makes it usable, and the only place a person can close one.
  function renderActionRows(items, options) {
    const opts = options || {};
    if (!items.length) return '<p class="empty" style="font-size:.8rem;">Nothing outstanding.</p>';
    return items.map(a => {
      const due = a.dueAt ? String(a.dueAt).slice(0,10) : '';
      const overdue = a.overdue && a.status === 'open';
      const dueTxt = due ? `<span class="scope-item-type" style="color:${overdue ? '#e5484d' : 'var(--muted)'};">${overdue ? '⚠️ ' : ''}${due}</span>` : '';
      const owner = a.owner ? `<span class="scope-item-type">${escHtml(a.owner)}</span>` : '';
      const scope = opts.showScope && a.clientName ? `<span class="scope-item-type">${escHtml(a.clientName)}</span>` : '';
      const done = a.status !== 'open' ? '' :
        `<button class="btn btn-sm btn-ghost" style="padding:.1rem .4rem;font-size:.7rem;" title="Mark done" onclick="event.stopPropagation(); completeActionItem('${a.id}')">✓</button>`;
      // The compact source link — the same RAISED_IN read the Actions tab's
      // Source column renders, shrunk to an icon for the narrow pane.
      const src = a.sourceId
        ? `<button class="btn btn-sm btn-ghost" style="padding:.1rem .35rem;font-size:.7rem;" title="Open the record this was extracted from" onclick="event.stopPropagation(); openActionSource('${a.sourceId}','${a.sourceLabel || ''}')">${a.sourceLabel === 'DiaryEntry' ? '📝' : '📄'}</button>`
        : '';
      return `<div class="scope-item-row">
        ${owner}${scope}${dueTxt}
        <span class="scope-item-name">${escHtml(a.text || '')}</span>
        ${src}
        ${done}
      </div>`;
    }).join('');
  }

  // The Actions tab is a table, not the compact row list the client panel uses.
  // The panel's rows are read at a glance in a narrow pane; the tab has the
  // width to lay owner, scope, due date and the commitment out in columns.
  function renderActionTable(items) {
    if (!items.length) return '<p class="empty" style="font-size:.85rem;">Nothing outstanding.</p>';
    const rows = items.map(a => {
      const due = a.dueAt ? String(a.dueAt).slice(0,10) : '';
      const overdue = a.overdue && a.status === 'open';
      const dueCell = due
        ? `<span style="color:${overdue ? '#e5484d' : 'inherit'};">${overdue ? '⚠️ ' : ''}${escHtml(due)}</span>`
        : '';
      const scope = a.clientName
        ? escHtml(a.clientName + (a.contextName ? ' › ' + a.contextName : ''))
        : (a.contextName ? escHtml(a.contextName) : '');
      const done = a.status !== 'open' ? '' :
        `<button class="btn btn-sm btn-ghost" style="padding:.1rem .4rem;font-size:.7rem;" title="Mark done" onclick="event.stopPropagation(); completeActionItem('${a.id}')">✓</button>`;
      // The read half of RAISED_IN: a commitment the register extracted names
      // the record its text came from, so "what did I promise in that
      // meeting" is one click away from the meeting itself. A manual item
      // (sourceLabel 'manual', no sourceId) has nothing to link to.
      const src = a.sourceId
        ? `<button class="btn btn-sm btn-ghost" style="padding:.1rem .4rem;font-size:.7rem;" title="Open the record this was extracted from" onclick="event.stopPropagation(); openActionSource('${a.sourceId}','${escHtml(a.sourceLabel || '')}')">${a.sourceLabel === 'DiaryEntry' ? '📝 Meeting' : '📄 Record'}</button>`
        : '';
      return `<tr style="border-bottom:1px solid var(--border);">
        <td style="padding:.4rem .5rem;white-space:nowrap;">${a.owner ? escHtml(a.owner) : ''}</td>
        <td style="padding:.4rem .5rem;">${scope}</td>
        <td style="padding:.4rem .5rem;white-space:nowrap;">${dueCell}</td>
        <td style="padding:.4rem .5rem;">${escHtml(a.text || '')}</td>
        <td style="padding:.4rem .5rem;white-space:nowrap;">${src}</td>
        <td style="padding:.4rem .5rem;text-align:right;">${done}</td>
      </tr>`;
    }).join('');
    return `<table style="width:100%; border-collapse:collapse; font-size:.85rem;">
      <thead><tr style="text-align:left; border-bottom:1px solid var(--border);">
        <th style="padding:.4rem .5rem;">Owner</th>
        <th style="padding:.4rem .5rem;">Scope</th>
        <th style="padding:.4rem .5rem;">Due</th>
        <th style="padding:.4rem .5rem;">Commitment</th>
        <th style="padding:.4rem .5rem;">Source</th>
        <th style="padding:.4rem .5rem;text-align:right;"></th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
  }

  // Deep-link from a commitment to the record its text was extracted from.
  // selectDiaryEntry already handles an entry the diary tab has not loaded
  // yet (it refetches and retries), so the diary branch is two calls.
  function openActionSource(id, label) {
    if (!id) return;
    const isDiary = String(label || '').toLowerCase() in {diary: 1, diaryentry: 1, diary_entry: 1};
    if (isDiary) { switchTab('diary'); selectDiaryEntry(id); }
    else showFactInMemories(id);
  }

  async function loadMyActions() {
    const el = document.getElementById('my-actions-list');
    if (!el) return;
    try {
      // The register is scoped by the same client filter as the rest of the
      // app. A concrete client or project is a server-side filter; 'active'
      // and 'unassigned' are modes the endpoint cannot express, so they are
      // applied here over the fetched set — matching memPassesScope's rule
      // that an unscoped record passes 'active' but not a named client.
      const params = {status: 'open'};
      if (clientFilter && clientFilter !== 'all' && clientFilter !== 'active' && clientFilter !== 'unassigned') {
        params.clientId = clientFilter;
      }
      if (contextFilter) params.contextId = contextFilter;
      const data = await api.get('action-items', params);
      let items = (data && data.items) || [];
      if (clientFilter === 'unassigned') items = items.filter(a => !a.clientId);
      else if (clientFilter === 'active') items = items.filter(a => !a.clientId || clientActiveMap[a.clientId] !== false);
      el.innerHTML = renderActionTable(items);
    } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load actions.</p>'; }
  }

  async function createActionItem() {
    const text = (document.getElementById('new-action-text') || {}).value || '';
    if (!text.trim()) { toast('What is owed?'); return; }
    const owner = (document.getElementById('new-action-owner') || {}).value || '';
    const due = (document.getElementById('new-action-due') || {}).value || '';
    try {
      await api.post('action-items', {text: text.trim(), owner: owner.trim() || null,
                                      dueAt: due || null});
      ['new-action-text','new-action-owner','new-action-due'].forEach(id => {
        const box = document.getElementById(id); if (box) box.value = '';
      });
      toast('✅ Action recorded');
      await loadMyActions();
    } catch(e) { toastApiError(e, 'Could not record the action'); }
  }

  async function completeActionItem(id) {
    try {
      await api.post('action-items/' + id, {status: 'done'});
      await loadMyActions();
      const panel = document.querySelector('.scope-items-panel.open');
      if (panel) { panel.dataset.loaded = ''; panel.classList.remove('open'); }
    } catch(e) { toastApiError(e, 'Could not update the action'); }
  }

  async function createClient() {
    const inp = document.getElementById('new-client-name');
    const name = (inp ? inp.value : '').trim();
    if (!name) { toast('Enter a client name first'); return; }
    try {
      await api.post('clients', {name});
      toast('✅ Client created');
      if (inp) inp.value = '';
      await loadClients();
    } catch(e) { toastApiError(e, e && e.status === 409 ? 'Client name already exists' : 'Could not create client'); }
  }

  // Add a project under the client card that owns it. There is no standalone
  // Projects page: a project is only meaningful under its client, and the
  // client card is where the client's own projects are listed — a second
  // surface for the same rows was one more place to get the gating wrong.
  async function createProjectFor(clientId) {
    const inp = document.getElementById('new-project-name-' + clientId);
    const name = (inp ? inp.value : '').trim();
    if (!clientId) { toast('Select a client first'); return; }
    if (!name) { toast('Enter a project name first'); return; }
    try {
      await api.post('contexts', {name, clientId});
      toast('✅ Project created');
      if (inp) inp.value = '';
      await loadClients();
    } catch(e) { toastApiError(e, e && e.status === 409 ? 'Project name already exists for this client' : 'Could not create project'); }
  }

  async function deleteClient(id) {
    const c = (clientListCache || []).find(x => x.id === id);
    if (!confirm(`Delete client "${c ? c.name : id}" and unlink all its facts and diary entries? The items themselves will not be deleted.`)) return;
    try {
      await api.delete('clients/' + id);
      toast('🗑️ Client deleted');
      await loadClients();
      await loadMemories();
    } catch(e) { toast('⚠️ Could not delete client'); }
  }

  async function deleteContext(id) {
    let name = '';
    (clientListCache || []).forEach(c => (c.contexts || []).forEach(x => { if (x.id === id) name = x.name; }));
    if (!confirm(`Delete project "${name || id}" and unlink all its facts and diary entries? The items themselves will not be deleted.`)) return;
    try {
      await api.delete('contexts/' + id);
      toast('🗑️ Project deleted');
      await loadClients();
      await loadMemories();
    } catch(e) { toast('⚠️ Could not delete project'); }
  }

  async function toggleContext(id, active) {
    try {
      await api.put('contexts/' + id, {active});
      toast(active ? 'Project activated 📌' : 'Project deactivated 📌');
      await loadClients();
      renderMemories();
      renderCategorySidebar();
    } catch(e) { toast('⚠️ Could not update project'); }
  }

  async function toggleClient(id, active) {
    try {
      await api.put('clients/' + id, {active});
      toast(active ? 'Client activated 📌' : 'Client deactivated 📌');
      await loadClients();
      renderMemories();
      renderCategorySidebar();
    } catch(e) { toast('⚠️ Could not update client'); }
  }

  async function toggleCrossClient(id, crossClient) {
    try {
      await api.put('clients/' + id, {crossClient});
      toast(crossClient ? 'Marked as cross-client' : 'Cross-client flag removed');
      await loadClients();
    } catch(e) { toast('⚠️ Could not update client'); }
  }

  async function ensureClients() {
    if (!clientListCache.length) { try { await loadClients(); } catch(_) {} }
  }

  async function renameClient(id) {
    const c = (clientListCache || []).find(x => x.id === id);
    const next = prompt('Rename client', c ? c.name : '');
    if (next === null) return;
    const name = next.trim();
    if (!name || (c && name === c.name)) return;
    try {
      await api.put('clients/' + id, {name});
      toast('✏️ Client renamed');
      await loadClients();
      await loadMemories();
    } catch(e) { toastApiError(e, e && e.status === 409 ? 'That client name already exists' : 'Could not rename client'); }
  }

  async function renameContext(id) {
    let current = '';
    (clientListCache || []).forEach(c => (c.contexts || []).forEach(x => { if (x.id === id) current = x.name; }));
    const next = prompt('Rename project', current);
    if (next === null) return;
    const name = next.trim();
    if (!name || name === current) return;
    try {
      await api.put('contexts/' + id, {name});
      toast('✏️ Project renamed');
      await loadClients();
      await loadMemories();
    } catch(e) { toastApiError(e, e && e.status === 409 ? 'That project name already exists for this client' : 'Could not rename project'); }
  }

  function showFactInMemories(id) {
    // Navigate to Memories tab and select the fact
    switchTab('memories');
    selectFact(id);
  }

  async function startFactEditById(id) {
    // Navigate to Memories tab, select and immediately open edit for the fact
    switchTab('memories');
    selectFact(id);
    await startFactEdit(id);
  }

  function goToDiaryDate(dateStr) {
    if (!dateStr) return;
    switchTab('diary');
    // Set the date filter to that date and navigate
    setTimeout(() => {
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
    }, 150);
  }

  let reclassifyTimer = null;

  async function startReclassify() {
    if (!confirm('Reclassify ALL memories and diary entries? Existing client assignments will be replaced. This runs in the background.')) return;
    const btn = document.getElementById('reclassify-btn');
    try {
      const job = await api.post('maintenance/reclassify', {});
      if (btn) btn.disabled = true;
      renderReclassify(job);
      pollReclassify();
    } catch(e) {
      if (e && e.status === 409) { toastApiError(e, 'Reclassification already running'); pollReclassify(); }
      else toast('⚠️ Could not start reclassification');
    }
  }

  function renderReclassify(job) {
    const el = document.getElementById('reclassify-status');
    const track = document.getElementById('reclassify-track');
    const bar = document.getElementById('reclassify-bar');
    const btn = document.getElementById('reclassify-btn');
    if (!el) return;
    if (!job || job.state === 'idle') {
      el.textContent = '';
      if (track) track.style.display = 'none';
      return;
    }
    const pct = job.total ? Math.round(100 * job.done / job.total) : 0;
    if (track) track.style.display = job.state === 'running' ? 'block' : 'none';
    if (bar) bar.style.width = pct + '%';
    if (job.state === 'running') {
      el.textContent = `🔄 Classifying… ${job.done}/${job.total} (${job.linked} linked)`;
    } else if (job.state === 'done') {
      // `total` only counts what was classified, so without the manual count
      // a vault where most entries have a chosen client reads as if the run
      // ignored them.
      const kept = job.manual_skipped ? ` ${job.manual_skipped} left on their set client/project.` : '';
      el.textContent = `✅ Done — ${job.linked}/${job.total} linked, ${job.unlinked} generic.${kept}`;
      if (btn) btn.disabled = false;
    } else if (job.state === 'error') {
      el.textContent = `⚠️ Failed: ${job.error || 'unknown error'}`;
      if (btn) btn.disabled = false;
    }
  }

  async function loadReclassifyStatus() {
    try {
      const job = await api.get('maintenance/reclassify');
      renderReclassify(job);
      if (job && job.state === 'running') pollReclassify();
    } catch(_) {}
  }

  async function pollReclassify() {
    if (reclassifyTimer) { clearInterval(reclassifyTimer); reclassifyTimer = null; }
    let running = true;
    const tick = async () => {
      try {
        const job = await api.get('maintenance/reclassify');
        renderReclassify(job);
        running = !!job && job.state === 'running';
      } catch(_) { running = false; }
      if (!running && reclassifyTimer) { clearInterval(reclassifyTimer); reclassifyTimer = null; }
    };
    await tick();
    if (running && !reclassifyTimer) reclassifyTimer = setInterval(tick, 2000);
  }

  // ---- Backup & restore ---------------------------------------------------
  // Savepoints are fetched on demand, never watched on a timer:
  //   - once on initial load (deduped so re-entering the tab is free)
  //   - on manual refresh
  //   - polled only while a backup/restore is actually in flight
  // A job that is already running when the page opens is adopted, so its
  // result is still picked up, but an idle vault makes no requests.
  // ---------------------------------------------------------------------
  // ── Live notes tab ─────────────────────────────────────────────────────
  //
  // The browser holds only the session cookie; the ASR token lives in
  // sessions.db and is replayed by the WebSocket proxy. Start is disabled
  // until Setup reports a saved key, and the empty state says where to add it.
  //
  // Live job and gate state arrive as SSE messages; there is no /status poll.
  // An idle tab makes no requests.

  const LIVE_JOB_ACTIVE = ['queued', 'running', 'starting'];

  function fmtClock(sec) {
    const total = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const mm = String(m).padStart(2, '0');
    const ss = String(s).padStart(2, '0');
    return h ? h + ':' + mm + ':' + ss : mm + ':' + ss;
  }

  function liveStatusLabel(record) {
    const status = (record && record.status) || 'idle';
    if (status === 'recording') return 'Recording';
    if (status === 'paused') return 'Paused';
    if (status === 'processing') return 'Updating note';
    if (status === 'deferred') return 'Update deferred';
    if (status === 'error') return 'Last update failed';
    return 'Idle';
  }

  async function loadLiveLanguages(force) {
    if (liveLanguagesLoaded && !force) return;
    try {
      const data = await api.get('live/languages');
      const langs = (data && Array.isArray(data.languages)) ? data.languages : [];
      const sel = document.getElementById('live-language');
      if (!sel) return;
      const current = (liveDetail && liveDetail.transcription &&
        liveDetail.transcription.language) || sel.value || 'auto';
      const autoLabel = (data && data.supports_auto === false)
        ? 'Auto language (English fallback)' : 'Auto language';
      let html = '<option value="auto">' + escHtml(autoLabel) + '</option>';
      html += langs.filter(l => l && l.code).map(l =>
        '<option value="' + escHtml(l.code) + '">' +
        escHtml(l.name || l.code) + '</option>').join('');
      const known = current === 'auto' ||
        langs.some(l => l && String(l.code) === String(current));
      if (!known && current) {
        html += '<option value="' + escHtml(current) + '">' +
          escHtml(current) + '</option>';
      }
      sel.innerHTML = html;
      sel.value = current;
      liveLanguagesLoaded = true;
    } catch (e) {
      // Keep the static fallback options already in the select.
    }
  }

  async function loadLive(opts) {
    const force = !!(opts && opts.force);
    const staleIf = opts && typeof opts.staleIf === 'function' ? opts.staleIf : null;
    if (livePendingSelection) return;
    const selectionAtStart = liveSelectionToken;
    const stale = () => (
      selectionAtStart !== liveSelectionToken ||
      !!livePendingSelection ||
      (staleIf ? staleIf() : false)
    );
    if (liveLoadInFlight) return liveLoadInFlight;
    if (liveLoaded && !force && liveSessions.length) {
      if (stale()) return;
      renderLive();
      return;
    }
    liveLoadInFlight = (async () => {
      try {
        const data = await api.get('live/transcriptions');
        if (stale()) return;
        liveSessions = data.transcriptions || [];
        liveLoaded = true;
        renderLiveSessions();
        const known = liveSessions.some(t => t.id === activeLiveTranscriptionId);
        if (!known) activeLiveTranscriptionId = liveSessions.length ? liveSessions[0].id : null;
        if (activeLiveTranscriptionId) {
          await openLiveTranscription(activeLiveTranscriptionId, {
            force: force,
            silent: true,
            background: true,
            staleIf: staleIf || undefined,
          });
        } else {
          liveDetail = null;
          renderLiveWorkspace();
        }
      } catch (e) {
        if (stale()) return;
        const el = document.getElementById('live-session-list');
        if (el) el.innerHTML = '<div class="empty">⚠️ Could not load transcriptions' +
          (e && e.status ? ' (' + e.status + ')' : '') + '</div>';
      } finally {
        liveLoadInFlight = null;
      }
    })();
    return liveLoadInFlight;
  }

  function renderLive() {
    renderLiveSessions();
    renderLiveWorkspace();
  }

  function renderLiveSessions() {
    const el = document.getElementById('live-session-list');
    if (!el) return;
    if (!liveSessions.length) {
      el.innerHTML = '<div class="empty">No recordings yet.<br>Press <strong>＋ New recording</strong>.</div>';
      return;
    }
    el.innerHTML = liveSessions.map(t => {
      const active = t.id === activeLiveTranscriptionId;
      const scope = [t.clientName, t.contextName].filter(Boolean).join(' / ');
      const meta = [liveStatusLabel(t), (t.segmentCount || 0) + ' segments', scope]
        .filter(Boolean).join(' · ');
      return '<div class="live-session' + (active ? ' active' : '') + '"' +
        ' onclick="openLiveTranscription(\'' + escHtml(t.id) + '\')">' +
        '<div class="live-session-title">' + escHtml(t.name || 'Untitled recording') + '</div>' +
        '<div class="live-session-meta">' + escHtml(meta) + '</div></div>';
    }).join('');
  }

  async function openLiveTranscription(id, opts) {
    opts = opts || {};
    const background = !!opts.background;
    if (background && livePendingSelection) return;
    if (liveRecording && id !== activeLiveTranscriptionId) {
      toast('⚠️ Stop or pause the current recording before switching');
      return;
    }
    if (!background) {
      liveSelectionToken += 1;
      livePendingSelection = null;
    }
    if (!opts.force && id === activeLiveTranscriptionId && liveDetail &&
        liveDetail.transcription && liveDetail.transcription.id === id) {
      renderLive();
      return;
    }
    const selectionToken = liveSelectionToken;
    const autoToken = background ? ++liveAutoOpenToken : 0;
    if (!background) livePendingSelection = { token: selectionToken, id: id };
    const staleResponse = () => {
      if (selectionToken !== liveSelectionToken) return true;
      if (background && (autoToken !== liveAutoOpenToken || livePendingSelection)) return true;
      return typeof opts.staleIf === 'function' && opts.staleIf();
    };
    try {
      const detail = await api.get('live/transcriptions/' + encodeURIComponent(id));
      if (staleResponse()) return;
      const sameLoaded = activeLiveTranscriptionId === id && liveDetail &&
        liveDetail.transcription && liveDetail.transcription.id === id;
      const previousTranscript = sameLoaded ? liveDetail.transcript : null;
      const previousTranscriptJob = sameLoaded ? liveTranscriptJob : null;
      const incomingTranscript = detail.transcript || {
        text: '', revision: 0, updatedAt: null, throughSeq: 0,
      };
      const currentRevision = Number(
        (previousTranscript && previousTranscript.revision) || 0);
      const incomingRevision = Number(incomingTranscript.revision || 0);
      activeLiveTranscriptionId = id;
      liveDetail = detail;
      liveDetail.transcript = (sameLoaded && incomingRevision < currentRevision)
        ? previousTranscript : incomingTranscript;
      liveJob = detail.job || null;
      liveTranscriptJob = mergeLiveTranscriptJob(
        detail.transcriptJob || null, previousTranscriptJob);
      liveLoadedTranscriptionId = id;
      liveEditingSegmentId = null;
      liveOffset = (detail.segments || []).reduce((m, s) => Math.max(m, Number(s.endSec) || 0), 0);
      if (!liveRecording) {
        livePaused = detail.transcription && detail.transcription.status === 'paused';
      }
      renderLive();
      scheduleLivePoll();
    } catch (e) {
      if (staleResponse()) return;
      toastApiError(e, 'Could not open that transcription');
    } finally {
      if (!background && livePendingSelection &&
          livePendingSelection.token === selectionToken) {
        livePendingSelection = null;
      }
    }
  }

  function renderLiveWorkspace() {
    const empty = document.getElementById('live-empty');
    const workspace = document.getElementById('live-workspace');
    if (!empty || !workspace) return;
    const has = !!(liveDetail && liveDetail.transcription);
    empty.style.display = has ? 'none' : 'block';
    workspace.classList.toggle('active', has);
    if (!has) return;

    const t = liveDetail.transcription;
    const name = document.getElementById('live-name');
    if (name && document.activeElement !== name) name.value = t.name || '';
    renderLiveSelects(t);
    renderLiveTranscript();
    renderLiveSegments();
    renderLiveNote();
    renderLiveControls(t);
  }

  function renderLiveSelects(t) {
    const clientSel = document.getElementById('live-client');
    const contextSel = document.getElementById('live-context');
    if (!clientSel || !contextSel) return;
    const clients = clientListCache || [];
    const currentClient = t.clientId || '';
    clientSel.innerHTML = '<option value="">No client</option>' + clients.map(c =>
      '<option value="' + escHtml(c.id) + '">' + escHtml(c.name) + '</option>').join('');
    clientSel.value = currentClient;
    const client = clients.find(c => c.id === currentClient);
    const contexts = (client && client.contexts) || [];
    contextSel.innerHTML = '<option value="">No project</option>' + contexts.map(c =>
      '<option value="' + escHtml(c.id) + '">' + escHtml(c.name) + '</option>').join('');
    contextSel.value = t.contextId || '';
    // A job reads the current scope to choose candidate facts, so a change
    // mid-flight is refused by the server and should not look available here.
    const locked = liveRecording || liveJobActive(liveJob) ||
      !!(t && (t.liveActive || t.controlledElsewhere));
    clientSel.disabled = locked;
    contextSel.disabled = locked;
    if (clientSel) clientSel.disabled = locked || !clients.length;
    if (contextSel) contextSel.disabled = locked || !contexts.length;
    const lang = document.getElementById('live-language');
    if (lang) { lang.value = t.language || 'auto'; lang.disabled = locked; }
    const tmpl = document.getElementById('live-template');
    if (tmpl) { tmpl.value = t.noteTemplate || ''; tmpl.disabled = locked; }
  }

  function renderLiveControls(t) {
    const start = document.getElementById('live-start-btn');
    const pause = document.getElementById('live-pause-btn');
    const resume = document.getElementById('live-resume-btn');
    const stop = document.getElementById('live-stop-btn');
    const del = document.getElementById('live-delete-btn');
    const update = document.getElementById('live-update-btn');
    const rebuild = document.getElementById('live-rebuild-btn');
    const token = document.getElementById('live-token-missing');
    const state = document.getElementById('live-state');
    if (token) token.classList.toggle('show', !asrTokenSet);
    const liveActive = !!(t && t.liveActive);
    const elsewhere = !!(t && t.controlledElsewhere);
    // `t.status === 'recording'` is the other half of the Start guard: the
    // local flag is cleared the instant a capture ends (including when one
    // never became active), and a row the server has not yet repaired still
    // names a recording. Starting against it is a guaranteed 409.
    if (start) start.disabled = !asrTokenSet || liveRecording || liveActive || elsewhere || (t && t.status === 'recording');
    if (pause) pause.disabled = !liveRecording || livePaused || elsewhere;
    if (resume) resume.disabled = !liveRecording || !livePaused || elsewhere;
    if (stop) stop.disabled = !liveRecording || elsewhere;
    const busy = liveJobActive(liveJob);
    const transcriptBusy = liveTranscriptJobActive(liveTranscriptJob);
    // `liveGatePending` is the gate the server still holds, which outlives the
    // browser's own pause/stop. Without it the buttons are enabled during the
    // tail drain and every click there is a 409. Note actions stay disabled
    // for the whole recording in both background modes: audio wins and the
    // server triggers the note on pause/stop.
    if (del) del.disabled = liveRecording || liveActive || elsewhere || busy || transcriptBusy || liveGatePending;
    if (update) update.disabled = liveRecording || busy || transcriptBusy || (liveGatePending && !liveBackgroundSummarize);
    if (rebuild) rebuild.disabled = liveRecording || busy || transcriptBusy || (liveGatePending && !liveBackgroundSummarize);
    if (state) {
      if (elsewhere) state.textContent = (t && t.status === 'recording')
        ? 'Recording in another browser — view only.'
        : 'Paused in another browser — view only.';
      else if (liveActive && !liveRecording) state.textContent = (t && t.status === 'recording')
        ? 'Recording in another tab — view only.'
        : 'Paused in another tab — view only.';
      else if (liveGatePending && !liveBackgroundSummarize) state.textContent = 'Finishing the last seconds…';
      else if (liveRecording && livePaused) state.textContent = 'Paused — the current section is being summarised.';
      else if (liveRecording) state.textContent = 'Recording — audio is being transcribed.';
      else state.textContent = liveStatusLabel(t) + (t.segmentCount ? ' · ' + t.segmentCount + ' segments' : '');
    }
  }

  function renderLiveTranscript() {
    const el = document.getElementById('live-reconstructed-transcript');
    const state = document.getElementById('live-transcript-state');
    const transcript = (liveDetail && liveDetail.transcript) || { text: '' };
    const processedText = typeof transcript.text === 'string' ? transcript.text : '';
    const segments = (liveDetail && liveDetail.segments) || [];
    const pendingField = s => s && s.reconstructed === false &&
      String(s.pendingText != null ? s.pendingText : s.text || '').trim();
    const pending = segments.filter(pendingField);
    const pendingRaw = pending.map(s =>
      String(s.pendingText != null ? s.pendingText : s.text || '').trim()
    ).join(' ');
    if (el) {
      if (processedText && pendingRaw) {
        el.innerHTML = escHtml(processedText.replace(/\s+$/, '')) +
          ' <span class="live-pending-raw">' +
          escHtml(pendingRaw) + '</span>';
      } else if (processedText) {
        el.innerHTML = '';
        el.textContent = processedText;
      } else if (pendingRaw) {
        el.innerHTML = '<span class="live-pending-raw">' +
          escHtml(pendingRaw) + '</span>';
      } else {
        el.textContent = '';
        el.innerHTML = '<div class="empty">No reconstructed speech yet.</div>';
      }
    }
    if (state) {
      const job = liveTranscriptJob;
      let line = '';
      if (job) {
        if (job.status === 'error') {
          line = '⚠️ Transcript reconstruction failed' +
            (job.error ? ': ' + job.error : '');
        } else if (liveTranscriptJobActive(job)) {
          line = 'Reconstructing speech…';
        } else if (job.status === 'deferred') {
          line = 'Transcript reconstruction deferred' +
            (job.error ? ': ' + job.error : '');
        }
      }
      state.textContent = line;
    }
  }

  function renderLiveSegments() {
    const el = document.getElementById('live-segments');
    const count = document.getElementById('live-segment-count');
    const rawCount = document.getElementById('live-raw-count');
    const segments = (liveDetail && liveDetail.segments) || [];
    if (rawCount) rawCount.textContent = String(segments.length);
    if (!el) return;
    if (count) count.textContent = segments.length ? segments.length + ' segment' + (segments.length === 1 ? '' : 's') : '';
    if (!segments.length) {
      el.innerHTML = '<div class="empty">No segments yet. Start recording to capture speech.</div>';
      return;
    }
    // One speaker run reads as a paragraph: the timestamp and the speaker name
    // belong to the first turn of the run, not to every fragment. A live turn
    // ends on 320ms of silence, so one spoken sentence arrives as several
    // segments and repeating the label turned the pane into a list of captions.
    let runSpeaker = null;
    el.innerHTML = segments.map(s => {
      const editing = s.id === liveEditingSegmentId;
      const continued = s.speaker === runSpeaker;
      runSpeaker = s.speaker;
      const speaker = (!continued && s.speaker) ? '<div class="live-segment-speaker">' + escHtml(s.speaker) + '</div>' : '';
      const body = editing
        ? '<textarea id="live-seg-edit-' + escHtml(s.id) + '">' + escHtml(s.text || '') + '</textarea>' +
          '<div style="margin-top:.35rem;display:flex;gap:.35rem;">' +
          '<button class="btn btn-sm btn-primary" onclick="saveLiveSegment(\'' + escHtml(s.id) + '\')">Save</button>' +
          '<button class="btn btn-sm" onclick="cancelLiveSegmentEdit()">Cancel</button></div>'
        : '<div class="live-segment-text">' + escHtml(s.text || '') + '</div>';
      const t = liveDetail && liveDetail.transcription;
      const actions = editing || liveRecording ||
        !!(t && (t.liveActive || t.controlledElsewhere)) ? '' :
        '<div class="live-segment-actions">' +
        '<button class="btn" title="Edit segment" onclick="editLiveSegment(\'' + escHtml(s.id) + '\')">✏️</button>' +
        '<button class="btn" title="Delete segment" onclick="deleteLiveSegment(\'' + escHtml(s.id) + '\')">🗑</button></div>';
      // The time cell stays in place but empty, so the text column does not
      // shift left under the run it belongs to.
      return '<div class="live-segment">' +
        '<div class="live-segment-time">' + (continued ? '' : fmtClock(s.startSec)) + '</div>' +
        '<div class="live-segment-body">' + speaker + body + '</div>' + actions + '</div>';
    }).join('');
  }

  function openLiveNoteInMemories() {
    const note = liveDetail && liveDetail.note;
    if (note) showFactInMemories(note.id);
  }

  function renderLiveNote() {
    const body = document.getElementById('live-note-body');
    const refs = document.getElementById('live-references');
    const saved = document.getElementById('live-note-saved');
    const title = document.getElementById('live-note-title');
    const open = document.getElementById('live-open-note-btn');
    if (!body) return;
    const note = liveDetail && liveDetail.note;
    if (title) title.textContent = note && note.name ? note.name : '';
    if (open) open.disabled = !note;
    if (!note) {
      body.innerHTML = '<div class="live-note-empty">Nothing summarised yet. Pause or stop the recording to update the note.</div>';
      if (refs) refs.innerHTML = '';
      if (saved) saved.textContent = '';
    } else {
      body.innerHTML = marked.parse(note.text || '');
      const list = note.references || [];
      if (refs) {
        refs.innerHTML = list.map(r =>
          '<span class="live-ref-badge" onclick="showFactInMemories(\'' + escHtml(r.id) + '\')" ' +
          'title="Open this fact">🔗 ' + escHtml(r.name || r.id) + '</span>').join('');
      }
      if (saved) saved.textContent = list.length ? list.length + ' referenced fact' + (list.length === 1 ? '' : 's') : 'Saved';
    }
    renderLiveJob();
  }

  // The job payload carries the phase, but the banner used to say only
  // "Updating the note": a compaction or template-selection pass then looked
  // like a stalled update. An unknown phase falls back to the raw name.
  const LIVE_PHASE_LABELS = {
    queued: 'Queued', summarising: 'Updating the note', compacting: 'Compacting',
    formatting: 'Formatting', committing: 'Saving', done: 'Done',
    deferred: 'Paused', error: 'Failed',
  };
  function livePhaseLabel(phase) { return LIVE_PHASE_LABELS[phase] || phase || ''; }

  function renderLiveJob() {
    const el = document.getElementById('live-job-banner');
    if (!el) return;
    const job = liveJob;
    el.className = 'live-job-banner';
    if (!job || !job.status || job.status === 'idle' || job.status === 'done') {
      el.textContent = '';
      return;
    }
    el.classList.add('show');
    if (job.status === 'error') {
      el.classList.add('error');
      el.textContent = '⚠️ Note update failed: ' + (job.error || 'unknown error') +
        '. The transcript is intact — try Update now again.';
      return;
    }
    el.classList.add('warn');
    if (job.status === 'deferred') {
      el.textContent = '⏸ Update paused — recording resumed before it could save. ' +
        'The transcript is safe; pause again to summarise it.';
      return;
    }
    let text = '⏳ ' + (livePhaseLabel(job.phase) || 'Updating the note') +
      (job.window && job.windows > 1
        ? ' · window ' + job.window + '/' + job.windows : '') +
      (job.consumedSegments ? ' (' + job.consumedSegments + ' segments so far)' : '') + '…';
    // A tool round is the slowest, least legible part of a window; naming the
    // call makes a long lookup read as work instead of a hang.
    if (job.tool) {
      text += '\n🔧 ' + job.tool +
        (job.toolCalls > 1 ? ' · ' + job.toolCalls + ' calls' : '');
    }
    el.textContent = text;
  }

  function stopLivePoll() {
    if (livePollTimer) { clearTimeout(livePollTimer); livePollTimer = null; }
    livePollToken++;
  }

  function liveJobActive(job) {
    return !!(job && LIVE_JOB_ACTIVE.indexOf(job.status) !== -1);
  }

  function liveTranscriptJobActive(job) {
    return !!(job && (job.status === 'queued' || job.status === 'running'));
  }

  function liveTranscriptJobTerminal(job) {
    return !!(job && (job.status === 'done' || job.status === 'error'
                      || job.status === 'deferred'));
  }

  function mergeLiveTranscriptJob(incoming, current) {
    if (!incoming) return current || null;
    if (!current) return incoming;
    if (current.transcriptionId && incoming.transcriptionId &&
        current.transcriptionId !== incoming.transcriptionId) {
      return incoming;
    }
    const inRev = Number(incoming.revision || 0);
    const curRev = Number(current.revision || 0);
    if (liveTranscriptJobTerminal(current)) {
      if (!liveTranscriptJobTerminal(incoming) && inRev < curRev) {
        return current;
      }
      if (liveTranscriptJobTerminal(incoming) && inRev < curRev) {
        return current;
      }
      return incoming;
    }
    if (liveTranscriptJobTerminal(incoming)) return incoming;
    if (current.status === 'running' && incoming.status === 'queued') {
      return current;
    }
    if (inRev < curRev) return current;
    return incoming;
  }

  function liveConflictIsGatePriority(err) {
    const detail = String((err && (err.detail || err.message)) || '');
    return /audio has priority/i.test(detail);
  }

  function sseOpen() {
    return !!(sseSource && sseSource.readyState === 1);
  }

  // One push says more than the poll ever did: the whole job snapshot, the
  // moment it changes. `liveJobActive` is hoisted, so this is safe to call
  // from a listener registered before the definition below.
  function onLiveJobEvent(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    liveJob = data;
    renderLiveJob();
    // Guarded: an event can arrive before a transcription is open in the pane,
    // and `renderLiveControls(null)` reads the record to label the state.
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
    if (liveJobActive(liveJob)) {
      // The next push drives the panel; there is no HTTP status poll.
      return;
    }
    stopLivePoll();
    // Terminal: the transcription row and the segment list changed too, and
    // one detail read is cheaper than pushing every segment.
    openLiveTranscription(data.transcriptionId, {
      force: true, silent: true, background: true,
    });
  }

  function onLiveTranscriptionsChanged(data) {
    if (!data || !data.transcriptionId) return;
    loadLive({ force: true });
  }

  function upsertLiveSegment(segment) {
    if (!segment || !segment.id) return;
    if (!liveDetail || !liveDetail.transcription) return;
    const segments = liveDetail.segments = liveDetail.segments || [];
    const idx = segments.findIndex(item => item.id === segment.id);
    if (idx >= 0) segments[idx] = Object.assign({}, segments[idx], segment);
    else segments.push(segment);
    segments.sort((a, b) => {
      const av = Number(a.startSec || 0), bv = Number(b.startSec || 0);
      if (av !== bv) return av - bv;
      return Number(a.seq || 0) - Number(b.seq || 0);
    });
    liveDetail.transcription.segmentCount = segments.length;
    liveOffset = Math.max(liveOffset, Number(segment.endSec) || 0);
    renderLiveSegments();
    renderLiveTranscript();
  }

  function onLiveSegmentAdded(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    upsertLiveSegment(data.segment);
  }

  function onLiveSegmentUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    upsertLiveSegment(data.segment);
  }

  function onLiveTranscriptUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    if (!liveDetail || !liveDetail.transcription) return;
    if (!data.transcript) return;
    const current = Number((liveDetail.transcript && liveDetail.transcript.revision) || 0);
    const incoming = Number(data.transcript.revision || 0);
    if (!(incoming > current)) return;
    liveDetail.transcript = data.transcript;
    if (Array.isArray(data.reconstructedSegmentIds)) {
      const done = new Set(data.reconstructedSegmentIds.map(String));
      (liveDetail.segments || []).forEach(s => {
        if (s && done.has(String(s.id))) s.reconstructed = true;
      });
    }
    renderLiveTranscript();
  }

  function onLiveTranscriptJob(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    const merged = mergeLiveTranscriptJob(data, liveTranscriptJob);
    if (!merged || merged === liveTranscriptJob) return;
    liveTranscriptJob = merged;
    renderLiveTranscript();
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function onLiveNoteUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    if (!liveDetail || !liveDetail.transcription) return;
    if (!data.note) return;
    liveDetail.note = data.note;
    if (!liveDetail.note.references) liveDetail.note.references = [];
    liveDetail.transcription.noteId = data.note.id;
    liveDetail.transcription.noteTitle = data.note.name;
    renderLiveNote();
    renderLiveSessions();
  }

  function onLiveGateReleased(data) {
    const id = data && data.transcriptionId;
    if (id && activeLiveTranscriptionId && id !== activeLiveTranscriptionId) return;
    liveGatePending = false;
    // Remembered, not just delivered: the waiter for this release is usually
    // registered a second or two later (the stop handler waits 1.8 s for the
    // server's segment writer), and a push nobody was listening for is
    // indistinguishable from a push that never came.
    if (id) liveGateReleased = { id, at: Date.now() };
    // Wake anybody awaiting the release before re-rendering, so a click that
    // was queued behind the gate does not also trip the poll fallback.
    const waiters = liveGateWaiters;
    liveGateWaiters = [];
    waiters.forEach(resolve => { try { resolve(true); } catch (e) {} });
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function onLiveGateState(data) {
    if (!data || data.recording !== false || !liveGatePending) return;
    liveGatePending = false;
    if (activeLiveTranscriptionId) {
      liveGateReleased = { id: activeLiveTranscriptionId, at: Date.now() };
    }
    const waiters = liveGateWaiters;
    liveGateWaiters = [];
    waiters.forEach(resolve => { try { resolve(true); } catch (e) {} });
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function scheduleLivePoll() {
    // Live status is delivered as SSE messages (`live_note_job`,
    // `live_gate_released`, `live_gate_state`), never by polling `/status`.
    stopLivePoll();
  }

  async function createLiveTranscription() {
    const suggested = 'Live notes — ' + new Date().toLocaleString();
    const name = prompt('Name this recording', suggested);
    if (name === null) return;
    const body = { name: name.trim() || suggested, language: 'auto' };
    // A specific client filter is a useful default; 'all'/'active' are not ids.
    if (clientFilter && clientFilter !== 'all' && clientFilter !== 'active') body.clientId = clientFilter;
    if (contextFilter) body.contextId = contextFilter;
    try {
      const data = await api.post('live/transcriptions', body);
      const t = data.transcription;
      liveLoaded = false;
      await loadLive({force: true});
      await openLiveTranscription(t.id, {force: true});
      toast('🎙️ Recording created');
    } catch (e) {
      toastApiError(e, 'Could not create a recording');
    }
  }

  async function renameLiveTranscription() {
    const input = document.getElementById('live-name');
    if (!input || !liveDetail || !liveDetail.transcription) return;
    const name = input.value.trim();
    if (!name || name === liveDetail.transcription.name) return;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {name: name});
      liveDetail = detail;
      liveSessions = liveSessions.map(t => t.id === detail.transcription.id ? detail.transcription : t);
      renderLiveSessions();
    } catch (e) {
      toastApiError(e, 'Could not rename the recording');
      renderLiveWorkspace();
    }
  }

  async function updateLiveScope() {
    if (!liveDetail || !liveDetail.transcription) return;
    const clientId = document.getElementById('live-client').value || null;
    const previousClient = liveDetail.transcription.clientId || null;
    // The old project belongs to the old client, so carrying its id into a
    // client change asks the server for a cross-client pair and is refused.
    const contextId = clientId === previousClient
      ? (document.getElementById('live-context').value || null)
      : null;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {
        clientId: clientId, contextId: clientId ? contextId : null,
      });
      liveDetail = detail;
      liveBackgroundSummarize = !!detail.backgroundSummarize;
      liveJob = detail.job || liveJob;
      liveSessions = liveSessions.map(t => t.id === detail.transcription.id ? detail.transcription : t);
      renderLive();
      toast('Scope updated');
    } catch (e) {
      toastApiError(e, 'Could not update the client or project');
      renderLiveWorkspace();
    }
  }

  async function updateLiveLanguage() {
    if (!liveDetail || !liveDetail.transcription) return;
    const lang = document.getElementById('live-language').value || 'auto';
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {language: lang});
      liveDetail = detail;
      toast('Language set to ' + lang);
    } catch (e) {
      toastApiError(e, 'Could not update the language');
      renderLiveWorkspace();
    }
  }

  async function updateLiveTemplate() {
    if (!liveDetail || !liveDetail.transcription) return;
    const el = document.getElementById('live-template');
    const noteTemplate = (el && el.value) ? el.value : null;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {noteTemplate: noteTemplate});
      liveDetail = detail;
      const label = (el && el.options[el.selectedIndex]) ? el.options[el.selectedIndex].text : (noteTemplate || 'Auto');
      toast('Note template: ' + label);
    } catch (e) {
      toastApiError(e, 'Could not update the note template');
      renderLiveWorkspace();
    }
  }

  function editLiveSegment(id) {
    liveEditingSegmentId = id;
    renderLiveSegments();
  }

  function cancelLiveSegmentEdit() {
    liveEditingSegmentId = null;
    renderLiveSegments();
  }

  async function saveLiveSegment(id) {
    const el = document.getElementById('live-seg-edit-' + id);
    if (!el || !liveDetail) return;
    try {
      const data = await api.patch(
        'live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id) +
        '/segments/' + encodeURIComponent(id), {text: el.value});
      const idx = (liveDetail.segments || []).findIndex(s => s.id === id);
      if (idx !== -1) liveDetail.segments[idx] = data.segment;
      liveEditingSegmentId = null;
      renderLiveSegments();
      toast('Segment updated');
    } catch (e) {
      toastApiError(e, 'Could not update the segment');
    }
  }

  async function deleteLiveSegment(id) {
    if (!liveDetail) return;
    if (!confirm('Delete this transcript segment? If it has already been summarised, the note will be updated to remove its section.')) return;
    try {
      await api.delete('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id) +
        '/segments/' + encodeURIComponent(id));
      liveDetail.segments = (liveDetail.segments || []).filter(s => s.id !== id);
      renderLiveSegments();
      toast('Segment deleted');
    } catch (e) {
      toastApiError(e, 'Could not delete the segment');
    }
  }

  // The server keeps the audio gate closed until its segment writer and the ASR
  // tail are finished, which outlives the browser's own stop/pause by a second
  // or three. Asking it is the only honest answer to "may I summarise yet" --
  // the local flags are a guess, and acting on the guess is what made a pause
  // answer 409 on its own summarise.
  //
  // A push settles it: `live_gate_released` arrives the moment the gate opens,
  // and `live_gate_state` on SSE connect covers a reconnect. There is no
  // `/status` poll.
  async function settleLiveGate(id, timeoutMs) {
    // The push settles this, and it usually arrived before this was called.
    // `liveGateReleased` is the event we kept for exactly that ordering.
    if (liveGateReleased && liveGateReleased.id === id) {
      liveGateReleased = null;
      return true;
    }
    const waitMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 1500;
    return await waitForLiveGate(waitMs);
  }

  function waitForLiveGate(timeoutMs) {
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        liveGateWaiters = liveGateWaiters.filter(fn => fn !== done);
        resolve(false);
      }, timeoutMs);
      const done = (value) => {
        clearTimeout(timer);
        resolve(value);
      };
      liveGateWaiters.push(done);
    });
  }

  function awaitLiveGate(id, timeoutMs) {
    if (!liveGatePending) return Promise.resolve(true);
    return settleLiveGate(id, timeoutMs).then(free => {
      liveGatePending = false;
      renderLiveControls(liveDetail && liveDetail.transcription);
      return free;
    });
  }

  async function summarizeLive() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveGatePending && !liveBackgroundSummarize) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveRecording) {
      toast('⚠️ Stop the recording first — audio has priority');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    const id = liveDetail.transcription.id;
    try {
      const data = await api.post('live/transcriptions/' + encodeURIComponent(id) + '/summarize', {});
      liveJob = data.job || liveJob;
      renderLiveJob();
      renderLiveControls(liveDetail.transcription);
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        // The race the disabled buttons exist to avoid, so the answer is to
        // wait for the gate rather than to report a failure the user cannot act on.
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Update now again');
        return;
      }
      if (e && e.status === 409) {
        // A transcript reconstruction or note job is already running, or the
        // button state was stale: refresh the panel instead of waiting on a
        // gate release that may never come.
        toastApiError(e, 'Could not summarise the transcript');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not summarise the transcript');
    }
  }

  async function regenerateLiveTranscript() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveGatePending && !liveBackgroundSummarize) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveRecording) {
      toast('⚠️ Stop the recording first — audio has priority');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    if (!confirm('Regenerate the transcript from the raw segments? Manual transcript edits are replaced.')) return;
    const id = liveDetail.transcription.id;
    try {
      const data = await api.post('live/transcriptions/' + encodeURIComponent(id) + '/regenerate', {});
      liveJob = data.job || liveJob;
      renderLiveJob();
      renderLiveControls(liveDetail.transcription);
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Update now again');
        return;
      }
      if (e && e.status === 409) {
        toastApiError(e, 'Could not regenerate the transcript');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not regenerate the transcript');
    }
  }

  async function rebuildLiveNote() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) { toast('⚠️ Stop the recording before rebuilding the note'); return; }
    if (liveGatePending) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    if (!confirm('Rebuild the note from the whole transcript? This replaces the current note text and loses any manual edits.')) return;
    const id = liveDetail.transcription.id;
    const url = 'live/transcriptions/' + encodeURIComponent(id) + '/reprocess';
    try {
      let data = await api.post(url, {mode: 'all'});
      if (data.job && data.job.status === 'up_to_date') {
        if (!confirm('The note is already up to date. Rebuild it anyway?')) return;
        data = await api.post(url, {mode: 'all', force: true});
      }
      liveJob = data.job || liveJob;
      liveTab = 'notes';
      renderLive();
      renderLiveJob();
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Rebuild note again');
        return;
      }
      if (e && e.status === 409) {
        toastApiError(e, 'Could not rebuild the note');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not rebuild the note');
    }
  }

  /* The level meter. It is lit only while a capture is actually sending: the
     capture emits `level` only for blocks it sent, so a paused or stopped
     recorder cannot leave the bars standing at the last level and read as live. */
  function setLiveVu(level) {
    const vu = document.getElementById('live-vu');
    if (!vu) return;
    const n = vu.children.length;
    if (!n) return;
    const clamped = Math.max(0, Math.min(1, Number(level) || 0));
    const lit = Math.round(clamped * n);
    vu.classList.add('on');
    for (let i = 0; i < n; i++) {
      const bar = vu.children[i];
      const on = i < lit;
      bar.style.height = on ? (35 + Math.round(65 * (i + 1) / n)) + '%' : '15%';
      bar.style.background = on ? '' : 'var(--border)';
    }
  }

  function clearLiveVu() {
    const vu = document.getElementById('live-vu');
    if (!vu) return;
    vu.classList.remove('on');
    for (let i = 0; i < vu.children.length; i++) {
      vu.children[i].style.height = '15%';
      vu.children[i].style.background = 'var(--border)';
    }
  }

  async function startLiveRecording() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) return;
    // The row can outlive the socket that set it (a reload, a restart, a
    // dropped stream): the server repairs such rows on read, but a client
    // that looks free while the row is still `recording` would send every
    // press into the server's 409. Ask again instead of proceeding.
    if (liveDetail.transcription.status === 'recording') {
      toast('⚠️ The server still shows this recording as active — wait a moment and try again');
      return;
    }
    if (liveDetail.transcription.controlledElsewhere) {
      toast('⚠️ This recording is active in another browser — control it there');
      return;
    }
    if (liveDetail.transcription.liveActive) {
      toast('⚠️ This recording is already active in another tab — control it there');
      return;
    }
    if (!asrTokenSet) {
      await loadAsrToken({force: true});
      if (!asrTokenSet) {
        toast('⚠️ Save your asr-mcp key in Setup first');
        return;
      }
    }
    // A recording closes the gate: any remembered release is from before it.
    liveGateReleased = null;
    cancelLiveStopRefresh();
    stopLivePoll();
    const startToken = ++liveStartToken;
    liveRecording = true;
    livePaused = false;
    renderLiveControls(liveDetail.transcription);
    const id = liveDetail.transcription.id;
    const handlers = {
      open: () => { liveRecording = true; renderLiveControls(liveDetail.transcription); },
      message: (payload) => {
        if (!payload || typeof payload !== 'object') return;
        if (payload.type === 'transcript') {
          // Raw segments arrive from the persisted live_segment_added SSE
          // event below; the socket message is kept for protocol compatibility.
        } else if (payload.type === 'paused') {
          // The server released the gate before it sent this, and its pause
          // pipeline owns the note update after reconstructing the transcript.
          liveGatePending = false;
          livePaused = true;
          renderLiveControls(liveDetail.transcription);
        } else if (payload.type === 'resumed') {
          livePaused = false;
          renderLiveControls(liveDetail.transcription);
        } else if (payload.type === 'error') {
          toast('⚠️ ' + (payload.message || 'The transcription service reported an error'));
        } else if (payload.type === 'empty') {
          // asr-mcp's speech gate rejected the turn. One rejected turn is
          // ordinary (a cough, a door), but a session where EVERY turn is
          // rejected looks live -- meter moving, socket open -- and stays
          // empty forever. The score is the only evidence the user can act
          // on: a low one means the microphone is picking up something that
          // is not speech.
          const score = typeof payload.speech_score === 'number'
            ? ' (speech likelihood ' + Math.round(payload.speech_score * 100) + '%)' : '';
          const state = document.getElementById('live-state');
          if (state) state.textContent = 'Audio received, no speech detected' + score + ' — still recording';
        }
      },
      pausing: () => {
        const state = document.getElementById('live-state');
        if (state) state.textContent = 'Finishing the current segment…';
        clearLiveVu();
      },
      resuming: () => {
        const state = document.getElementById('live-state');
        if (state) state.textContent = 'Reconnecting the microphone…';
      },
      level: (v) => setLiveVu(v),
      stopped: () => { onLiveCaptureStopped(id); },
      silent: (err) => {
        // The socket is open and the recorder looks live, but nothing has been
        // produced. Say so: this state is otherwise indistinguishable from "no
        // one has spoken yet", and the cause is usually a suspended audio context.
        toast('⚠️ ' + (err && err.message ? err.message : 'No microphone audio is being sent'));
      },
      closed: (info) => {
        if (info && info.code === 4409) asrTokenSet = false;
        if (info && info.reason && info.code && info.code !== 1000 && info.code !== 1001 && info.code !== 1005) {
          toast('⚠️ ' + info.reason);
        }
        onLiveCaptureStopped(id);
      },
      error: (err) => {
        toast('⚠️ ' + (err && err.message ? err.message : 'Live transcription failed'));
        onLiveCaptureStopped(id);
      },
    };
    try {
      const startedAttempt = await LiveCapture.start(id, handlers);
      if (startToken !== liveStartToken &&
          LiveCapture._startAttempt === startedAttempt) {
        // Stop was pressed while the microphone or the socket was still
        // opening. The capture that just landed is not one the user asked
        // for, and leaving it running would put the panel back into Recording
        // with a Stop they already pressed.
        await LiveCapture.stop(true);
      }
    } catch (e) {
      if (startToken === liveStartToken) {
        liveRecording = false;
        livePaused = false;
        renderLiveControls(liveDetail.transcription);
      }
    }
  }

  function cancelLiveStopRefresh() {
    liveStopRefreshToken += 1;
    if (liveStopRefreshTimer !== null) {
      clearTimeout(liveStopRefreshTimer);
      liveStopRefreshTimer = null;
    }
  }

  async function onLiveCaptureStopped(id) {
    const wasRecording = liveRecording;
    liveRecording = false;
    livePaused = false;
    clearLiveVu();
    // The socket is gone but the server is still draining its writer and the
    // ASR tail, so the gate is not free yet. Ask it instead of assuming.
    if (wasRecording) liveGatePending = true;
    renderLiveControls(liveDetail && liveDetail.transcription);
    if (!wasRecording) return;
    cancelLiveStopRefresh();
    const stopToken = liveStopRefreshToken;
    const stopSelectionToken = liveSelectionToken;
    const stopIsStale = () => (
      stopToken !== liveStopRefreshToken ||
      stopSelectionToken !== liveSelectionToken ||
      !!livePendingSelection ||
      activeLiveTranscriptionId !== id
    );
    const abandonIfStale = () => {
      if (stopToken !== liveStopRefreshToken) return true;
      if (stopSelectionToken !== liveSelectionToken ||
          livePendingSelection ||
          activeLiveTranscriptionId !== id) {
        liveGatePending = false;
        renderLiveControls(liveDetail && liveDetail.transcription);
        return true;
      }
      return false;
    };
    // The server drains its segment writer and ASR tail on stop; give it a
    // beat before the first read, then wait (SSE-driven) for the gate release
    // and read again so the final segments and `paused` label land together.
    // `staleIf` covers both detail opens and loadLive's list/internal detail
    // read, so a response landing after a switch or restart cannot overwrite
    // the newer selection while this refresh was awaiting it.
    liveStopRefreshTimer = setTimeout(async () => {
      liveStopRefreshTimer = null;
      if (abandonIfStale()) return;
      await openLiveTranscription(id, {
        force: true, silent: true, background: true, staleIf: stopIsStale,
      });
      if (abandonIfStale()) return;
      await loadLive({force: true, staleIf: stopIsStale});
      if (abandonIfStale()) return;
      await awaitLiveGate(id, LIVE_STOP_GATE_WAIT_MS);
      if (abandonIfStale()) return;
      await openLiveTranscription(id, {
        force: true, silent: true, background: true, staleIf: stopIsStale,
      });
      if (abandonIfStale()) return;
      await loadLive({force: true, staleIf: stopIsStale});
    }, LIVE_STOP_REFRESH_DELAY_MS);
  }

  async function pauseLiveRecording() {
    if (!liveRecording) { await summarizeLive(); return; }
    if (livePaused) { await summarizeLive(); return; }
    livePaused = true;
    liveGatePending = true;
    // A new gate cycle: the release we remembered belongs to the previous one.
    liveGateReleased = null;
    renderLiveControls(liveDetail && liveDetail.transcription);
    const state = document.getElementById('live-state');
    if (state) state.textContent = 'Finishing the current segment…';
    if (!LiveCapture.pause()) {
      livePaused = false;
      liveGatePending = false;
      await summarizeLive();
    }
  }

  function resumeLiveRecording() {
    if (!liveRecording) return;
    if (LiveCapture.resume()) {
      livePaused = false;
      renderLiveControls(liveDetail && liveDetail.transcription);
    }
  }

  async function stopLiveRecording() {
    if (!liveRecording) return;
    // Invalidate a start that is still in flight: it must not set the panel
    // back to Recording when it lands after this click.
    liveStartToken += 1;
    // The gate is about to close and reopen; the remembered release is stale.
    liveGateReleased = null;
    const state = document.getElementById('live-state');
    if (state) state.textContent = 'Saving the final segments…';
    // LiveCapture.stop() emits `stopped` synchronously after teardown, and
    // onLiveCaptureStopped refreshes the transcript after the server has had
    // time to drain its writer. Clearing the flags here would enable Start
    // while the server socket is still open, which it refuses with 4502.
    try {
      await LiveCapture.stop();
    } catch (e) {
      console.warn('LiveCapture.stop failed', e);
    }
    // `stop()` announces `stopped` only when it believed the capture was
    // active. When it was not -- a start still waiting for the microphone, or
    // a socket the server already closed -- nothing else would ever clear the
    // flag, and the panel would keep saying Recording with a Stop button that
    // does nothing.
    if (liveRecording) onLiveCaptureStopped(activeLiveTranscriptionId);
  }

  async function deleteLiveTranscription() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) { toast('⚠️ Stop the recording before deleting it'); return; }
    const t = liveDetail.transcription;
    if (t.controlledElsewhere) {
      toast('⚠️ This recording is active in another browser — control it there');
      return;
    }
    if (t.liveActive) {
      toast('⚠️ This recording is still open in another tab — control it there');
      return;
    }
    if (!confirm('Delete “' + (t.name || 'this recording') + '” and its running note? The transcript segments are removed and this cannot be undone.')) return;
    try {
      await api.delete('live/transcriptions/' + encodeURIComponent(t.id) + '?delete_note=1');
      activeLiveTranscriptionId = null;
      liveDetail = null;
      liveJob = null;
      liveLoaded = false;
      liveSessions = liveSessions.filter(x => x.id !== t.id);
      renderLive();
      await loadLive({force: true});
      toast('Recording deleted');
    } catch (e) {
      toastApiError(e, 'Could not delete the recording');
    }
  }

  function switchLiveTab(tab, opts) {
    if (LIVE_TABS.indexOf(tab) === -1) {
      console.warn('Unknown live sub-tab "' + tab + '"; falling back to transcription');
      tab = 'transcription';
    }
    liveTab = tab;
    document.querySelectorAll('.live-panel').forEach(p => p.classList.remove('active'));
    const panel = document.getElementById('live-pane-' + tab);
    if (panel) panel.classList.add('active');
    document.querySelectorAll('.mode-toggle button[id^="live-tab-"]').forEach(b => b.classList.remove('active'));
    const btn = document.getElementById('live-tab-' + tab);
    if (btn) btn.classList.add('active');
    if (!(opts && opts.silent)) saveSessionState();
  }

  // Live transcription key (Setup page)
  //
  // The plaintext is write-only: GET returns {set, hint} and the input is
  // deliberately never populated from the server. The Save button validates
  // the key against asr-mcp before storing it, so "saved" means "accepted".
  let asrTokenLoaded = false;
  let asrTokenInFlight = null;
  // Read by the Live notes tab: Start must be disabled before a key exists,
  // and the Setup card is the only place it can be added.
  let asrTokenSet = false;

  async function fetchAsrToken() {
    try {
      const data = await api.get('settings/asr-token');
      asrTokenLoaded = true;
      renderAsrToken(data || {});
    } catch (e) {
      asrTokenLoaded = false;
      const el = document.getElementById('asr-token-state');
      if (el) el.textContent = 'Could not load the saved key' + (e && e.status ? ' (' + e.status + ')' : '') + '.';
    }
  }

  /* ── Skills directory ──────────────────────────────────────────────────
     The catalogue is read by the server from skills/, so this list and the
     MCP `find_skills` tool can never disagree about what exists. It is
     fetched once per page load; a failure is stated rather than leaving a
     spinner, because the skills are still reachable by an MCP client. */
  async function loadSkills() {
    const box = document.getElementById('skills-list');
    if (!box) return;
    if (box.dataset.loaded) return;
    try {
      const data = await api.get('skills');
      box.dataset.loaded = '1';
      renderSkills((data && data.skills) || []);
    } catch (e) {
      box.textContent = 'Skills could not be loaded. They are still available to MCP clients.';
    }
  }

  function renderSkills(list) {
    const box = document.getElementById('skills-list');
    if (!box) return;
    if (!list.length) { box.textContent = 'No skills found in the skills/ directory.'; return; }
    box.innerHTML = '<ul style="list-style:none;margin:0;padding:0;">' + list.map(s =>
      `<li style="padding:.45rem 0;border-bottom:1px solid var(--border);">`
      + `<strong>${escHtml(s.name)}</strong>`
      + `<div style="font-size:.78rem;color:var(--muted);margin-top:.15rem;">${escHtml(s.description || '')}</div>`
      + `</li>`).join('') + '</ul>';
  }

  function loadAsrToken(opts) {
    const force = !!(opts && opts.force);
    if (asrTokenInFlight) return asrTokenInFlight;
    if (asrTokenLoaded && !force) return Promise.resolve();
    asrTokenInFlight = fetchAsrToken().finally(() => { asrTokenInFlight = null; });
    return asrTokenInFlight;
  }

  function renderAsrToken(data) {
    const state = document.getElementById('asr-token-state');
    const hint = document.getElementById('asr-token-hint');
    const test = document.getElementById('asr-token-test');
    const clear = document.getElementById('asr-token-clear');
    const input = document.getElementById('asr-token-input');
    const set = !!data.set;
    asrTokenSet = set;
    if (state) {
      state.textContent = set
        ? 'A key is saved (' + (data.hint || 'hidden') + '…). Recording can start.'
        : 'No key saved. Recording is disabled until you add one.';
      state.style.color = set ? 'var(--success)' : 'var(--danger)';
    }
    if (hint) hint.style.display = set ? 'none' : 'block';
    if (test) test.disabled = !set;
    if (clear) clear.disabled = !set;
    if (input) input.placeholder = set ? 'Replace the saved key…' : 'asr-mcp API key';
    // The Live tab may already be rendered behind this save (Setup and Live
    // are different pages, but the flag is global), and Start is gated on it.
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  async function saveAsrToken() {
    const input = document.getElementById('asr-token-input');
    const btn = document.getElementById('asr-token-save');
    const token = input ? input.value.trim() : '';
    if (!token) { toast('⚠️ Paste an asr-mcp API key first'); return; }
    try {
      if (btn) btn.disabled = true;
      const data = await api.put('settings/asr-token', { token: token });
      if (input) input.value = '';
      renderAsrToken(data || {});
      liveLanguagesLoaded = false;
      loadLiveLanguages(true);
      toast('✅ Key saved — live transcription is ready');
    } catch (e) {
      if (e && e.status === 400) {
        toastApiError(e, 'asr-mcp rejected that key');
      } else if (e && e.status === 503) {
        toastApiError(e, 'Could not reach asr-mcp to check the key');
      } else {
        toastApiError(e, 'Could not save the key');
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function testAsrToken() {
    const btn = document.getElementById('asr-token-test');
    try {
      if (btn) btn.disabled = true;
      const data = await api.post('settings/asr-token/test', {});
      const status = data && data.status;
      if (status === 'accepted') toast('✅ asr-mcp accepted the saved key');
      else if (status === 'rejected') toast('❌ asr-mcp rejected the saved key — save a new one');
      else toast('⚠️ Could not reach asr-mcp — check MEM_ASR_WS_URL and that it is running');
    } catch (e) {
      toastApiError(e, 'Could not test the saved key');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function clearAsrToken() {
    if (!confirm('Clear the saved asr-mcp key? Recording will be disabled until you save another.')) return;
    try {
      await api.delete('settings/asr-token');
      renderAsrToken({ set: false });
      toast('Key cleared');
    } catch (e) {
      toastApiError(e, 'Could not clear the key');
    }
  }

  // Access keys (Setup page)
  //
  // Loaded the same way as savepoints: once per visit, deduped, forced on
  // refresh or after a mutation. renderPSKs() is a pure renderer for the same
  // reason renderBackupStatus() is — a render that refetches its own input is
  // a request loop.
  // ---------------------------------------------------------------------
  const PSK_PREFIX = "{{PSK_PREFIX}}";
  const MCP_URL = "{{MCP_URL}}";
  const SESSION_MAX_AGE_DAYS = Math.round(Number("{{SESSION_MAX_AGE_DAYS}}"));
  let psksLoaded = false;
  let psksInFlight = null;
  let psksCache = [];

  async function fetchPSKs() {
    const list = document.getElementById('psk-list');
    try {
      const data = await api.get('psks');
      psksLoaded = true;
      renderPSKs(data.psks || []);
      renderSessions(data.sessions || []);
    } catch (e) {
      psksLoaded = false;
      if (list) list.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">\u26a0\ufe0f Could not load access keys${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function loadPSKs(opts) {
    const force = !!(opts && opts.force);
    if (psksInFlight) return psksInFlight;
    if (psksLoaded && !force) return Promise.resolve();
    psksInFlight = fetchPSKs().finally(() => { psksInFlight = null; });
    return psksInFlight;
  }

  function refreshPSKs() { return loadPSKs({ force: true }); }

  function fmtWhen(ts) {
    if (!ts) return 'never';
    const then = new Date(ts * 1000);
    if (Number.isNaN(then.getTime())) return 'never';
    const secs = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (secs < 90) return 'just now';
    if (secs < 5400) return Math.floor(secs / 60) + ' min ago';
    if (secs < 172800) return Math.floor(secs / 3600) + ' h ago';
    return then.toLocaleDateString();
  }

  function fmtDay(ts) {
    if (!ts) return '';
    const then = new Date(ts * 1000);
    return Number.isNaN(then.getTime()) ? '' : then.toLocaleDateString();
  }

  function renderPSKs(rows) {
    const el = document.getElementById('psk-list');
    if (!el) return;
    psksCache = rows;
    if (!rows.length) {
      el.innerHTML = '<div style="font-size:.9rem; color:var(--muted);">No access keys yet. Create one above, then paste it into the connection command.</div>';
      return;
    }
    el.innerHTML = rows.map(row => {
      const dead = row.status !== 'active';
      const label = row.label ? escHtml(row.label) : '<em style="color:var(--muted)">unlabelled</em>';
      const badge = dead
        ? '<span style="color:var(--muted)">' + escHtml(row.status) + '</span>'
        : '<span style="color:var(--success)">active</span>';
      const expiry = row.expires_at ? ' \u00b7 expires ' + fmtDay(row.expires_at) : '';
      const action = dead ? '' :
        '<button class="btn btn-sm" onclick="revokePSK(\'' + escHtml(row.id) + '\')">\ud83d\uddd1\ufe0f Revoke</button>';
      return '<div style="display:flex; gap:.75rem; align-items:center; padding:.5rem 0; border-bottom:1px solid var(--border);">' +
          '<div style="flex:1; min-width:0;">' +
            '<div><strong>' + label + '</strong> <code>' + escHtml(row.prefix) + '\u2026</code> ' + badge + '</div>' +
            '<div style="font-size:.8rem; color:var(--muted);">created ' + fmtWhen(row.created_at) +
              ' \u00b7 last used ' + fmtWhen(row.last_used_at) + expiry + '</div>' +
          '</div>' + action +
        '</div>';
    }).join('');
  }

  function renderSessions(rows) {
    const el = document.getElementById('session-list');
    if (!el) return;
    if (!rows.length) { el.textContent = 'No active browser sessions.'; return; }
    el.textContent = rows.length + ' active browser session' + (rows.length === 1 ? '' : 's') +
      '. They survive a server restart and a container rebuild, and end at logout or after ' +
      SESSION_MAX_AGE_DAYS + ' days.';
  }

  async function createPSK() {
    const label = document.getElementById('psk-label');
    const expiry = document.getElementById('psk-expiry');
    const btn = document.getElementById('psk-create-btn');
    const raw = expiry && expiry.value ? Number(expiry.value) : null;
    try {
      if (btn) btn.disabled = true;
      const created = await api.post('psks', { label: label ? label.value : '', expiresInDays: raw });
      if (label) label.value = '';
      showNewPSK(created.key);
      await loadPSKs({ force: true });
    } catch (e) {
      toastApiError(e, 'Could not create an access key');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // The only moment the plaintext key exists outside the browser, so it gets a
  // copy button, fills in the connection snippets, and stays up until the next
  // create. There is deliberately no way to ask for it again.
  function showNewPSK(key) {
    const box = document.getElementById('psk-new');
    const value = document.getElementById('psk-new-value');
    const cmd = document.getElementById('mcp-connect-cmd');
    const json = document.getElementById('mcp-connect-json');
    if (value) value.textContent = key;
    if (box) box.style.display = 'block';
    if (cmd) {
      cmd.textContent = 'claude mcp add --transport http memory-vault ' + MCP_URL +
        ' --header "Authorization: Bearer ' + key + '"';
    }
    if (json) {
      // textContent, not innerHTML: the key is browser-generated so it cannot
      // contain markup today, but this is the one place a secret is written
      // into the page and there is no reason to give it a parser.
      json.textContent = JSON.stringify({
        mcpServers: {
          'memory-vault': {
            type: 'http',
            url: MCP_URL,
            headers: { Authorization: 'Bearer ' + key },
          },
        },
      }, null, 2);
    }
    toast('\ud83d\udd11 Access key created \u2014 copy it now, it is not shown again', 8000);
  }

  async function copyNewPSK() {
    const value = document.getElementById('psk-new-value');
    if (!value || !value.textContent) return;
    try {
      await navigator.clipboard.writeText(value.textContent);
      toast('\ud83d\udccb Copied');
    } catch (_) {
      // The clipboard API needs a secure context, which a plain-HTTP visit to
      // the vault does not have. Selecting the text works everywhere.
      const range = document.createRange();
      range.selectNodeContents(value);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      toast('\ud83d\udccb Selected \u2014 press Ctrl+C', 4000);
    }
  }

  async function revokePSK(id) {
    const row = psksCache.find(r => r.id === id);
    const what = row && row.label ? ' ("' + row.label + '")' : '';
    if (!confirm('Revoke this access key' + what + '?\n\nAny client using it stops working immediately.')) return;
    try {
      await api.delete('psks/' + encodeURIComponent(id));
      await loadPSKs({ force: true });
      toast('\ud83d\uddd1\ufe0f Access key revoked');
    } catch (e) {
      if (e && e.status === 404) { await loadPSKs({ force: true }); toast('\u26a0\ufe0f That key is already gone'); }
      else toastApiError(e, 'Could not revoke the access key');
    }
  }

  let savepointsLoaded = false;
  let savepointsInFlight = null;
  // Same coalescing as the savepoint list, for the same reason: the Users panel
  // is reached from switchTab, from switchServiceTab and from a forced refresh
  // after an action, and three concurrent GETs each rendering the whole table
  // is three renders of the same data.
  let usersLoaded = false;
  let usersInFlight = null;
  let backupTimer = null;
  let backupSettled = true;

  function humanBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    const units = ['KB', 'MB', 'GB', 'TB'];
    let i = -1, v = n;
    do { v = v / 1024; i++; } while (v >= 1024 && i < units.length - 1);
    return v.toFixed(v >= 10 ? 0 : 1) + ' ' + units[i];
  }

  function humanStamp(iso) {
    if (!iso) return 'unknown time';
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    return d.toLocaleString();
  }

  function loadSavepoints(opts) {
    // Coalesces concurrent callers and skips the fetch once loaded, so
    // init() and switchTab('setup') firing together cost one request.
    // Pass {force:true} to reload regardless (manual refresh, after a job).
    const force = !!(opts && opts.force);
    if (savepointsInFlight) return savepointsInFlight;
    if (savepointsLoaded && !force) return Promise.resolve();
    savepointsInFlight = fetchSavepoints().finally(() => { savepointsInFlight = null; });
    return savepointsInFlight;
  }

  function refreshSavepoints() { return loadSavepoints({ force: true }); }

  async function fetchSavepoints() {
    const list = document.getElementById('savepoint-list');
    const sched = document.getElementById('backup-schedule');
    const keep = document.getElementById('backup-keep');
    try {
      const data = await api.get('backup/savepoints');
      const cfg = data.config || {};
      if (keep) keep.textContent = cfg.keep != null ? cfg.keep : '14';
      if (sched) {
        sched.textContent = cfg.enabled
          ? `🗓️ Daily at ${String(cfg.hour).padStart(2,'0')}:${String(cfg.minute).padStart(2,'0')} server time · keeping ${cfg.keep} · ${cfg.directory}`
          : `⏸️ Automatic backups are disabled (MEM_BACKUP_ENABLED=0) · ${cfg.directory}`;
      }
      savepointsLoaded = true;
      renderBackupStatus(data.status);
      renderSavepoints(data.savepoints || []);
      // Adopt a job already in flight (page reopened mid-backup) so its
      // completion still gets picked up. Guarded on backupSettled so the
      // post-completion refresh cannot re-arm a session that already applied
      // its result and double-reload.
      if (data.status && data.status.state === 'running' && backupSettled) startBackupPolling();
    } catch(e) {
      savepointsLoaded = false;
      if (list) list.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">⚠️ Could not load savepoints${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function renderSavepoints(savepoints) {
    const list = document.getElementById('savepoint-list');
    if (!list) return;
    if (!savepoints.length) {
      list.innerHTML = `<div style="font-size:.9rem; color:var(--muted);">No savepoints yet. Use <strong>Back up now</strong>, or wait for tonight's scheduled run.</div>`;
      return;
    }
    list.innerHTML = savepoints.map(s => {
      const c = s.counts || {};
      const failed = s.status !== 'complete';
      const meta = failed
        ? `<span style="color:var(--danger);">incomplete</span>`
        : `${c.nodes != null ? c.nodes + ' nodes' : ''}${c.relationships != null ? ', ' + c.relationships + ' links' : ''} · ${humanBytes(s.bytes)}`;
      const reason = s.reason === 'scheduled' ? 'automatic' : (s.reason || 'manual');
      return `<div style="display:flex; gap:.75rem; align-items:center; justify-content:space-between; padding:.6rem .7rem; margin-bottom:.4rem; border:1px solid var(--border); border-radius:8px;">
        <div style="min-width:0;">
          <div style="font-size:.9rem;">${escHtml(humanStamp(s.created_at))} <span style="color:var(--muted);">· ${escHtml(reason)}</span></div>
          <div style="font-size:.8rem; color:var(--muted);">${meta}</div>
        </div>
        <button class="btn btn-sm" style="white-space:nowrap;" ${failed ? 'disabled' : ''}
                onclick="runRestore('${escHtml(s.id)}')">${failed ? 'Unusable' : '♻️ Restore'}</button>
      </div>`;
    }).join('');
  }

  // Pure renderer. It must not fetch or reload anything: a 'done' state
  // re-rendered from a savepoint fetch would otherwise call back into
  // loadSavepoints() and self-perpetuate a request loop.
  function renderBackupStatus(job) {
    const el = document.getElementById('backup-status');
    const btn = document.getElementById('backup-now-btn');
    if (!el) return;
    if (btn) btn.disabled = !!(job && job.state === 'running');
    if (!job || job.state === 'idle') { el.textContent = ''; return; }
    if (job.state === 'running') {
      el.textContent = `🔄 ${job.operation === 'restore' ? 'Restoring' : 'Backing up'}… ${job.message || ''}`;
    } else if (job.state === 'done') {
      el.textContent = `✅ ${job.operation === 'restore' ? 'Restore' : 'Backup'} complete.`;
    } else if (job.state === 'error') {
      el.textContent = `⚠️ ${job.operation === 'restore' ? 'Restore' : 'Backup'} failed: ${job.error || 'unknown error'}`;
    }
  }

  async function runBackupNow() {
    try {
      renderBackupStatus(await api.post('backup/run', {}));
      startBackupPolling();
    } catch(e) {
      // 409 = a reclassify or an earlier backup already holds the lock.
      // startBackupPolling reads the current status and self-terminates.
      if (e && e.status === 409) { toastApiError(e, 'A maintenance job is already running'); startBackupPolling(); }
      else toast('⚠️ Could not start backup');
    }
  }

  async function runRestore(id) {
    const ok = confirm(
      `Restore savepoint ${id}?\n\n` +
      'This REPLACES every memory, diary entry and client with the contents of that savepoint.\n' +
      'Anything saved since then is lost.\n\n' +
      'Recommended: click "Back up now" first to keep the current state.'
    );
    if (!ok) return;
    try {
      renderBackupStatus(await api.post(`backup/restore/${encodeURIComponent(id)}`, {}));
      startBackupPolling();
    } catch(e) {
      if (e && e.status === 409) { toastApiError(e, 'A maintenance job is already running'); startBackupPolling(); }
      else toast('⚠️ Could not start restore');
    }
  }

  // Polling runs only for the lifetime of a single job. stopBackupPolling() is
  // reached on the first terminal state, so an idle vault makes no requests.
  function stopBackupPolling() {
    if (backupTimer) { clearInterval(backupTimer); backupTimer = null; }
  }

  function startBackupPolling() {
    stopBackupPolling();
    backupSettled = false;
    backupTimer = setInterval(backupTick, 2500);
    backupTick();
  }

  async function backupTick() {
    let job = null;
    try {
      job = await api.get('backup/status');
    } catch (_) {
      stopBackupPolling();
      return;
    }
    renderBackupStatus(job);
    if (job && job.state === 'running') return;   // still going — keep watching
    stopBackupPolling();                           // terminal — stop watching
    if (backupSettled || !job || job.state !== 'done') return;
    backupSettled = true;                          // apply completion once only
    try { await applyBackupCompletion(job); } catch (_) {}
  }

  async function applyBackupCompletion(job) {
    if (job.operation === 'restore') {
      // The whole vault just changed underneath us — drop every cached list.
      // allSettled keeps one failing loader from skipping the others.
      memories = []; diaryEntries = []; clientListCache = []; clientActiveMap = {}; graphLoaded = false;
      await Promise.allSettled([loadMemories(), loadClients(), loadDiary()]);
    }
    await refreshSavepoints();
  }

  async function loadMemories() {
    try {
      memories = await api.get('memories');
      document.getElementById('search-query').value = lastSearchQuery;
      document.getElementById('sort-order').value = lastSortOrder;
      renderMemories();
      renderCategorySidebar();
      renderGraphCategorySidebar();
      renderAlphabetFilter();
      if (selectedFactId) {
        selectFact(selectedFactId);
      }
    }
    catch(e) { document.getElementById('memories-list').innerHTML = '<p class="empty">⚠️ Could not load memories.</p>'; }
  }

  function renderCategorySidebar() {
    const el = document.getElementById('categories-sidebar');
    const counts = {};
    memories.forEach(m => { if (memPassesScope(m)) counts[m.category] = (counts[m.category] || 0) + 1; });
    const categories = Object.keys(counts).sort();
    // Build chips HTML
    const chipsHtml = categories.map(cat => {
        const isActive = activeCategory === cat;
        const className = 'chip' + (isActive ? ' active' : '');
        return `<div class="${className}" onclick="setCategory('${cat.replace(/'/g, "\\'")}')">${cat} <span class="count">${counts[cat]}</span></div>`;
    }).join('');
    // All chip
    const allActive = activeCategory === null;
    const allClass = 'chip' + (allActive ? ' active' : '');
    const totalVisible = memories.filter(memPassesScope).length;
    const allChip = `<div class="${allClass}" onclick="setCategory(null)">All <span class="count">${totalVisible}</span></div>`;
    el.innerHTML = allChip + chipsHtml;
    // Update datalist for add form
    const datalist = document.getElementById('category-datalist');
    if (datalist) datalist.innerHTML = categories.map(cat => `<option value="${escHtml(cat)}">`).join('');
  }

  function toggleGraphCategory(cat) {
    if (activeGraphCategories.has(cat)) {
        activeGraphCategories.delete(cat);
    } else {
        activeGraphCategories.add(cat);
    }
    renderGraphCategorySidebar();
    if (graphLoaded && !isBuildMode) {
        loadGraph();
    } else if (graphLoaded && isBuildMode) {
        loadGraph();
    }
    saveSessionState();
  }

  function clearGraphCategoryFilter() {
    activeGraphCategories.clear();
    renderGraphCategorySidebar();
    if (graphLoaded) {
        loadGraph();
    }
    saveSessionState();
  }

  function renderGraphCategorySidebar() {
    const el = document.getElementById('graph-categories-sidebar');
    if (!el) return;

    // The chip list stays vault-wide on purpose: it seeds the first-visit
    // init below, and a list scoped to the current client would leave every
    // later scope switch unable to show the other clients' categories at
    // all — the chips would never reappear to be re-enabled. Only the
    // counts are scoped: they say what the current canvas holds, and a chip
    // advertising a total the scope cannot reach reads as the filter being
    // broken.
    const categories = new Set();
    const counts = {};
    memories.forEach(m => {
        categories.add(m.category);
        if (memPassesScope(m)) counts[m.category] = (counts[m.category] || 0) + 1;
    });
    if (diaryEntries && diaryEntries.length > 0) {
        categories.add('Diary');
        counts['Diary'] = diaryEntries.filter(memPassesScope).length;
    }
    // The graph also carries Client and Context nodes, grouped under those
    // names. They were never added to the list, so the default init below
    // selected 'Client' -- a value no chip ever had, and never displayed.
    // A chip you cannot see is a filter that silently hides its nodes.
    // Their counts stay gross on purpose: both node kinds are always kept
    // under a scope filter, so the canvas really does hold every one of them.
    for (const extra of ['Client', 'Context']) {
      if (!categories.has(extra)) {
        categories.add(extra);
        counts[extra] = (clientListCache || []).filter(c => extra === 'Context' ? c.isContext : !c.isContext).length;
      }
    }
    const categoryList = Array.from(categories).sort();

    if (!activeGraphCategories.hasInit) {
      // Everything on, not a hardcoded pair. Pre-selecting People + Client was
      // written before the graph was scoped, and left a first-time visitor
      // looking at an almost empty canvas with no indication why.
      categoryList.forEach(c => activeGraphCategories.add(c));
      activeGraphCategories.hasInit = true;
    }

    const chipsHtml = categoryList.map(cat => {
        const isActive = activeGraphCategories.has(cat);
        const className = 'chip' + (isActive ? ' active' : '');
        return `<div class="${className}" onclick="toggleGraphCategory('${cat.replace(/'/g, "\\'")}')">${cat} <span class="count">${counts[cat] || 0}</span></div>`;
    }).join('');

    const allActive = activeGraphCategories.size === 0;
    const allClass = 'chip' + (allActive ? ' active' : '');
    const allChip = `<div class="${allClass}" onclick="clearGraphCategoryFilter()">All</div>`;

    el.innerHTML = allChip + chipsHtml;
  }


  function setCategory(cat) {
    activeCategory = cat;
    renderCategorySidebar();
    renderMemories();
    saveSessionState();
  }

  function renderAlphabetFilter() {
    const el = document.getElementById('alphabet-filter');
    const letters = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('');

    const usedLetters = new Set();
    // The letters come from the SCOPED set, not the whole vault. Rendering
    // them from every memory left a row of enabled letters that filtered to
    // nothing, which reads as "selecting a letter does not update" — the
    // click runs, the list is empty, and the letter stays lit.
    const scoped = memories.filter(memPassesScope);
    scoped.forEach(m => {
      const name = m.name || m.text || '';
      const first = name.trim()[0];
      if (first) usedLetters.add(first.toUpperCase());
    });

    el.innerHTML = letters.map(letter => {
      const isUsed = usedLetters.has(letter);
      const isActive = activeLetterFilter === letter;
      const className = 'alpha-btn' + (isActive ? ' active' : '') + (!isUsed ? ' disabled' : '');
      const onclick = isUsed ? `setLetterFilter('${letter}')` : '';
      return `<button class="${className}" ${onclick ? 'onclick="' + onclick + '"' : ''}>${letter}</button>`;
    }).join('');
  }

  function setLetterFilter(letter) {
    if (activeLetterFilter === letter) {
      activeLetterFilter = null;
    } else {
      activeLetterFilter = letter;
    }
    renderAlphabetFilter();
    renderMemories();
    saveSessionState();
  }

  function renderMemories() {
    const el = document.getElementById('memories-list');
    const query = document.getElementById('search-query').value.toLowerCase();
    const sort = document.getElementById('sort-order').value;
    lastSearchQuery = query;
    lastSortOrder = sort;
    saveSessionState();

    let filtered = memories.filter(m => {
      const matchCat = activeCategory === null || m.category === activeCategory;
      const mName = m.name ? m.name.toLowerCase() : '';
      const matchQuery = !query || m.text.toLowerCase().includes(query) || mName.includes(query) || m.category.toLowerCase().includes(query);
      const firstChar = (m.name || m.text || '').trim()[0] || '';
      const matchLetter = activeLetterFilter === null || firstChar.toUpperCase() === activeLetterFilter;
      return matchCat && matchQuery && matchLetter && memPassesScope(m);
    });

    const sortKey = m => (m.name || m.text || '').toLowerCase();
    filtered.sort((a, b) => {
      if (sort === 'newest') return (b.id || "").localeCompare(a.id || "");
      if (sort === 'oldest') return (a.id || "").localeCompare(b.id || "");
      if (sort === 'alphabetical') return sortKey(a).localeCompare(sortKey(b));
      if (sort === 'category') return a.category.localeCompare(b.category) || sortKey(a).localeCompare(sortKey(b));
      return 0;
    });

    if (!filtered.length) { el.innerHTML = '<p class="empty">No matching memories.</p>'; return; }

    /* Lazy-load: keep the full filtered array, render only the first batch */
    memVisible = filtered;
    memRendered = LAZY_BATCH;
    if (selectedFactId) {
      const selIdx = filtered.findIndex(m => m.id === selectedFactId);
      if (selIdx >= memRendered) memRendered = selIdx + 1;
    }
    renderMemoriesBatch();
  }

  function renderMemoriesBatch() {
    const el = document.getElementById('memories-list');
    if (memObserver) { memObserver.disconnect(); memObserver = null; }
    const sort = document.getElementById('sort-order').value;
    const slice = memVisible.slice(0, memRendered);
    let html;
    if (sort === 'category') {
      const groups = {};
      slice.forEach(m => { (groups[m.category] = groups[m.category] || []).push(m); });
      html = Object.keys(groups).sort().map(cat => `
        <div class="category-header">${escHtml(cat)}</div>
        ${groups[cat].map(m => renderMemoryListItem(m)).join('')}
      `).join('');
    } else {
      html = slice.map(m => renderMemoryListItem(m)).join('');
    }
    if (memRendered < memVisible.length) {
      html += `<div id="mem-sentinel" class="lazy-sentinel">Loading more… (${memVisible.length - memRendered} remaining)</div>`;
    }
    el.innerHTML = html;
    if (memRendered < memVisible.length) {
      const sentinel = document.getElementById('mem-sentinel');
      memObserver = new IntersectionObserver(entries => {
        if (entries.some(e => e.isIntersecting)) {
          memRendered += LAZY_BATCH;
          renderMemoriesBatch();
          saveSessionState();
        }
      }, { root: el });
      if (sentinel) memObserver.observe(sentinel);
    }
  }

  /* Compact list row — clicking selects the fact into the detail pane */
  function renderMemoryListItem(m) {
    const selected = selectedFactId === m.id ? ' selected' : '';
    return `<div class="memory-item${selected}" id="mem-${m.id}" onclick="selectFact('${m.id}')">
      <span class="memory-item-name">${escHtml(m.name || m.text || 'Unnamed')}</span>
      <span class="memory-item-cat">${escHtml(m.category)}</span>
    </div>`;
  }

  /* ── Fact Detail Pane ── */
  // Declared at top of script to allow loadSessionState initialization

  function selectFact(id) {
    const m = memories.find(x => x.id === id);
    if (m) {
      selectedFactId = id;
      /* Ensure the row exists when selection comes from outside the list (graph, session restore) */
      if (!document.getElementById('mem-' + id) && memVisible.length) {
        const idx = memVisible.findIndex(x => x.id === id);
        if (idx >= memRendered) { memRendered = idx + 1; renderMemoriesBatch(); }
      }
      document.querySelectorAll('#memories-list .memory-item').forEach(el => {
        el.classList.toggle('selected', el.id === 'mem-' + id);
      });
      const row = document.getElementById('mem-' + id);
      if (row) row.scrollIntoView({ block: 'nearest' });
      renderFactPane(m);
    } else {
      clearFactPane();
    }
    saveSessionState();
  }

  function clearFactPane() {
    selectedFactId = null;
    document.querySelectorAll('#memories-list .memory-item').forEach(el => el.classList.remove('selected'));
    const pane = document.getElementById('fact-pane');
    pane.innerHTML = `
      <div class="fact-pane-empty">
        <h3>No fact selected</h3>
        <p>Pick a fact from the list, or add a new one below.</p>
        <div style="width:100%; margin-top:1rem;">
          <div id="add-fact-inline" class="add-fact-form">
            <div class="fact-edit-field">
              <label for="new-name">Title</label>
              <input id="new-name" placeholder="Short name…">
            </div>
            <div class="fact-edit-field">
              <label for="new-text">Fact / Memory</label>
              ${mdBarHtml('new-text')}
              <textarea id="new-text" placeholder="e.g. I prefer dark mode editors" style="min-height:80px;"></textarea>
              ${mdPreviewHtml('new-text')}
            </div>
            <div class="fact-edit-row">
              <div class="fact-edit-field">
                <label for="new-category">Category</label>
                <input id="new-category" list="category-datalist" placeholder="General" value="General">
                <datalist id="category-datalist"></datalist>
              </div>
              <div class="fact-edit-field">
                <label for="new-tags">Tags</label>
                <input id="new-tags" placeholder="tag1, tag2">
              </div>
            </div>
            <div style="display:flex; justify-content:flex-end;">
              <button class="btn btn-primary" onclick="addMemory()">＋ Add Fact</button>
            </div>
          </div>
        </div>
      </div>`;
    // Repopulate datalist
    renderCategorySidebar();
    mdEditorWire('new-text');
    saveSessionState();
  }

  function renderFactPane(m, editMode = false) {
    const tags = (m.metadata && m.metadata.tags) || [];
    const pane = document.getElementById('fact-pane');

    if (editMode) {
      pane.innerHTML = `
        <div>
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:1rem; padding-bottom:.75rem; border-bottom:1px solid var(--border);">
            <span style="font-size:.8rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px;">Editing Fact</span>
            <button class="btn btn-ghost btn-sm" onclick="clearFactPane()">✕ Close</button>
          </div>
          <div class="add-fact-form">
            <div class="fact-edit-field">
              <label for="ep-name">Title</label>
              <input id="ep-name" value="${escHtml(m.name || '')}">
            </div>
            <div class="fact-edit-field">
              <label for="ep-text">Fact / Memory</label>
              ${mdBarHtml('ep-text')}
              <textarea id="ep-text" style="min-height:120px;">${escHtml(m.text)}</textarea>
              ${mdPreviewHtml('ep-text')}
            </div>
            <div class="fact-edit-row">
              <div class="fact-edit-field">
                <label for="ep-cat">Category</label>
                <select id="ep-cat">
                  <option value="People">People</option>
                  <option value="Technology">Technology</option>
                  <option value="Client">Client</option>
                  <option value="Project">Project</option>
                  <option value="Tool">Tool</option>
                </select>
              </div>
              <div class="fact-edit-field">
                <label for="ep-tags">Tags</label>
                <input id="ep-tags" value="${escHtml(tags.join(', '))}">
              </div>
            </div>
            <div class="fact-edit-row">
              <div class="fact-edit-field">
                <label for="ep-client">Client</label>
                <select id="ep-client" onchange="onEpClientChange()">
                  <option value="">— No client —</option>
                  ${(m.clientId && !clientListCache.some(c => c.id === m.clientId)) ? `<option value="${m.clientId}" selected>⚠️ ${escHtml(m.clientName || m.clientId)}</option>` : ''}
                  ${clientListCache.map(c => `<option value="${c.id}"${c.id === m.clientId ? ' selected' : ''}>${escHtml(c.name)}${c.crossClient ? ' [cross]' : ''}</option>`).join('')}
                </select>
              </div>
              <div class="fact-edit-field">
                <label for="ep-project">Project</label>
                <select id="ep-project"></select>
              </div>
            </div>
            <div class="fact-edit-field">
              <label>Related clients &amp; projects</label>
              <div style="display:flex; flex-wrap:wrap; gap:.35rem; align-items:center; margin-top:.35rem; min-height:2rem;">
                ${(m.relevantClients || []).filter(rc => rc.id !== m.clientId && rc.id !== m.contextId).map(rc => `
                  <span class="scope-chip scope-chip--relevant">${rc.kind === 'context' ? '📁 ' : ''}${escHtml(rc.name)}
                    <button class="scope-chip-remove" type="button" onclick="_factRemoveRelevant('${m.id}','${rc.id}')" title="Remove">×</button>
                  </span>
                `).join('') || '<span style="font-size:.8rem; color:var(--muted);">No related clients or projects.</span>'}
                <button class="scope-chip scope-chip--add" type="button" onclick="_factAddRelevant(this,'${m.id}')" title="Add related client or project">＋</button>
              </div>
            </div>
            <div id="ep-meta-section" style="margin:.5rem 0;"></div>
            <div style="display:flex; gap:.5rem; justify-content:flex-end;">
              <button class="btn btn-ghost btn-sm" onclick="renderFactPane(memories.find(x=>x.id==='${m.id}'))">Cancel</button>
              <button class="btn btn-primary btn-sm" onclick="saveFactEdit('${m.id}')">Save</button>
            </div>
          </div>
        </div>`;
      document.getElementById('ep-cat').value = m.category;
      document.getElementById('ep-client').value = m.clientId || '';
      fillEpProjects(m.clientId, m.contextId);
      renderMetaEditor(m);
      mdEditorWire('ep-text');
    } else {
      // A record another owner shared with this user. Every mutation below is
      // refused by the server with a 403, so on a read-only share these
      // controls can only ever produce an error toast — and read-only is the
      // first thing anyone tries, so "the buttons are broken" is the report it
      // earns. The client cards already gate on `shared`; these gate on
      // `readOnly`, which the widened read paths stamp on the record itself.
      //
      // The gated pieces are built as plain single-quoted strings BEFORE the
      // template below, so every interpolation in it is a bare variable name.
      // Nesting a template literal inside a ${} is legal JS, but it made this
      // block unreadable and one unbalanced backtick in it takes down the
      // entire dashboard script — which is exactly what happened the first
      // time this was written.
      const ro = !!m.readOnly;
      const q = (s) => "'" + String(s).replace(/'/g, "\\'") + "'";
      const cross = (clientListCache.find(c => c.id === m.clientId) || {}).crossClient ? ' [cross]' : '';
      // Visible only through a related project: the owner's own client and
      // project names are not this caller's to see, so the chips read as the
      // private values they are rather than leaking them.
      const hidden = !!m.primaryScopeHidden;
      const clientLabel = hidden ? '🏢 (private)' : '🏢 ' + (m.clientName ? escHtml(m.clientName) + cross : '—');
      const projectLabel = hidden ? '📁 (private)' : '📁 ' + (m.contextName ? escHtml(m.contextName) : '—');
      const chip = (cls, title, handler, label) => ro
        ? '<span class="scope-chip ' + cls + '">' + label + '</span>'
        : '<button class="scope-chip ' + cls + '" onclick="' + handler + '(this,' + q(m.id) + ')" title="' + title + '">' + label + '</button>';
      const relevant = (m.relevantClients || [])
        .filter(rc => rc.id !== m.clientId && rc.id !== m.contextId)
        .map(rc => '<span class="scope-chip scope-chip--relevant">' + (rc.kind === 'context' ? '📁 ' : '') + escHtml(rc.name)
          + (ro ? '' : '<button class="scope-chip-remove" onclick="_factRemoveRelevant(' + q(m.id) + ',' + q(rc.id) + ')" title="Remove">×</button>')
          + '</span>').join('');
      const addRelevant = ro ? '' : '<button class="scope-chip scope-chip--add" onclick="_factAddRelevant(this,' + q(m.id) + ')" title="Add related client or project">＋</button>';
      const actionsMenu = ro ? '' : '<button class="item-menu-btn" title="Actions" onclick="_showFactMenu(this)">☰</button>';
      const linkActions = ro ? '' : '<div class="fact-detail-actions"><button class="btn btn-ghost btn-sm" onclick="togglePaneLinkForm(' + q(m.id) + ')">🔗 Link</button></div>';
      const linkForm = ro ? '' : '<div id="pane-link-form-' + m.id + '" style="display:none; flex-direction:column; gap:.5rem; padding:.75rem; background:var(--bg); border-radius:6px; border:1px solid var(--border);">'
        + '<div style="font-size:.8rem; font-weight:600; color:var(--muted);">Link to a memory or diary entry</div>'
        + '<input type="search" id="pane-link-q-' + m.id + '" placeholder="Search memories &amp; diary…" autocomplete="off"'
        + ' oninput="paneLinkSearch(' + q(m.id) + ')" onkeydown="paneLinkKeys(' + q(m.id) + ', event)">'
        + '<div id="pane-link-results-' + m.id + '" class="pane-link-results"></div>'
        + '<div id="pane-link-chosen-' + m.id + '" class="pane-link-chosen" style="display:none;">'
        + '<span id="pane-link-chosen-name-' + m.id + '" style="flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></span>'
        + '<button class="btn btn-ghost btn-sm" onclick="paneLinkClear(' + q(m.id) + ')">Change</button>'
        + '</div>'
        + '<input id="pane-link-rel-' + m.id + '" placeholder="Relationship type (e.g. KNOWS)">'
        + '<div id="pane-link-relnote-' + m.id + '" class="result-snippet" style="display:none;">📓 Diary entries are linked with <code>MENTIONS</code> — the entry points at this fact, so no relationship type is needed.</div>'
        + '<div style="display:flex; gap:.5rem; justify-content:flex-end;">'
        + '<button class="btn btn-ghost btn-sm" onclick="document.getElementById(' + q('pane-link-form-' + m.id) + ').style.display=\'none\'">Cancel</button>'
        + '<button class="btn btn-primary btn-sm" onclick="savePaneLink(' + q(m.id) + ')">Link</button>'
        + '</div></div>';
      pane.innerHTML = `
        <div>
          <div class="fact-detail-header">
            <div>
              <div class="fact-detail-name">${escHtml(m.name || 'Unnamed')}</div>
              <span class="fact-detail-cat">${escHtml(m.category)}</span>
              <div class="fact-detail-scope diary-scope-row" style="display:flex; flex-wrap:wrap; gap:.4rem; margin-top:.35rem; align-items:center;">
                ${chip('scope-chip--client', 'Click to change client', '_factPickClient', clientLabel)}
                ${chip('scope-chip--project', 'Click to change project', '_factPickProject', projectLabel)}
                ${relevant}
                ${addRelevant}
              </div>
            </div>
            <div style="display:flex; gap:.25rem; align-items:center; flex-shrink:0;">
              ${actionsMenu}
              <button class="btn btn-ghost btn-sm" onclick="clearFactPane()" style="flex-shrink:0;" name="Close">✕</button>
            </div>
          </div>
          <div class="fact-detail-body markdown-body" style="margin:.75rem 0;">${marked.parse(m.text)}</div>
          ${tags.length ? `<div class="memory-meta" style="margin-bottom:.75rem;">${tags.map(t => `<span class="tag-badge">#${escHtml(t)}</span>`).join('')}</div>` : ''}
          <div id="fact-detail-meta" style="margin-bottom:.75rem;"></div>
          ${linkActions}
        </div>
        <div id="ep-link-section">
          ${renderLinkSection(m)}
        </div>
        ${linkForm}`;
      renderMetaDisplay(m);
    }
  }

  function renderMetaDisplay(m) {
    const el = document.getElementById('fact-detail-meta');
    if (!el) return;
    const meta = m.metadata || {};
    const skipKeys = new Set(['tags', 'aliases']);
    const rows = Object.entries(meta).filter(([k]) => !skipKeys.has(k));
    if (!rows.length) return;
    el.innerHTML = `<div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.3rem;">Metadata</div>
      <table style="width:100%; border-collapse:collapse; font-size:.8rem;">
        ${rows.map(([k, v]) => `<tr><td style="padding:2px 4px; color:var(--muted);">${escHtml(k)}</td><td style="padding:2px 4px;">${escHtml(String(v))}</td></tr>`).join('')}
      </table>`;
  }

  function renderMetaEditor(m) {
    const el = document.getElementById('ep-meta-section');
    if (!el) return;
    const meta = m.metadata || {};
    const skipKeys = new Set(['tags', 'aliases']);
    const rows = Object.entries(meta).filter(([k]) => !skipKeys.has(k));
    el.innerHTML = `<div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.3rem;">Metadata</div>
      <table id="meta-editor-table" style="width:100%; border-collapse:collapse; font-size:.8rem; margin-bottom:.3rem;">
        <thead><tr><th style="text-align:left; padding:2px 4px; color:var(--muted);">Key</th><th style="text-align:left; padding:2px 4px; color:var(--muted);">Value</th><th></th></tr></thead>
        <tbody>
          ${rows.map(([k, v]) => `<tr data-key="${escHtml(k)}">
            <td style="padding:2px 4px;"><input class="meta-key" value="${escHtml(k)}" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="meta-val" value="${escHtml(String(v))}" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" name="Delete">🗑️</button></td>
          </tr>`).join('')}
          <tr data-key="">
            <td style="padding:2px 4px;"><input class="meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" name="Delete">🗑️</button></td>
          </tr>
        </tbody>
      </table>
      <button class="btn btn-ghost btn-sm" onclick="addMetaRow()">➕ Add Row</button>`;
  }

  function removeMetaRow(btn) {
    const row = btn.closest('tr');
    const key = row.querySelector('.meta-key')?.value?.trim();
    const tbody = row.closest('tbody');
    if (key && key !== row.dataset.key) return;
    if (tbody.querySelectorAll('tr').length > 1) {
      row.remove();
    } else {
      row.querySelectorAll('input').forEach(i => i.value = '');
    }
  }

  function addMetaRow() {
    const table = document.getElementById('meta-editor-table');
    if (!table) return;
    const tbody = table.querySelector('tbody');
    const tr = document.createElement('tr');
    tr.innerHTML = `<td style="padding:2px 4px;"><input class="meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
      <td style="padding:2px 4px;"><input class="meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
      <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" name="Delete">🗑️</button></td>`;
    tbody.appendChild(tr);
    tr.querySelector('.meta-key').focus();
  }

  function getMetaFromEditor() {
    const table = document.getElementById('meta-editor-table');
    if (!table) return {};
    const meta = {};
    table.querySelectorAll('tbody tr').forEach(tr => {
      const k = tr.querySelector('.meta-key')?.value?.trim();
      const v = tr.querySelector('.meta-val')?.value?.trim();
      if (k) meta[k] = v;
    });
    return meta;
  }

  function renderLinkSection(m) {
    if (!m.links || !m.links.length) return '';
    const isFact = (l) => l.target_label === 'Fact' || !l.target_label;
    // A link between two records is a write, whichever end of it you are
    // looking at: editing the relationship type, or deleting it, is refused
    // with a 403 when this record belongs to another owner who shared it
    // read-only. So the buttons go rather than stay and fail. Client cards
    // gate on `shared`; records carry `readOnly` from the widened read paths.
    const ro = !!m.readOnly;
    return `<div style="margin-top:.5rem;">
      <div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.4rem;">Links</div>
      <div>
        ${m.links.map(l => {
          const isIncoming = l.direction === 'in';
          const displayRel = escHtml(l.rel);
          const displayName = escHtml(l.target_name || (l.target_text || '').substring(0,30));
          const icon = isIncoming ? (isFact(l) ? '🔗' : '📝') : '🔗';
          const label = isIncoming
            ? `${icon} ${displayName} ← ${displayRel}`
            : `${icon} ${displayRel} → ${displayName}`;
          // Plain strings, not nested template literals -- see renderFactPane.
          const q = (s) => "'" + String(s).replace(/'/g, "\\'") + "'";

          if (!isFact(l)) {
            return `<span class="link-badge" id="link-badge-${m.id}-${l.target_id}">
              <span class="link-content" style="cursor:pointer;" onclick="switchTab('diary');selectDiaryEntry('${l.target_id}')">${label}</span>
              ${ro ? '' : '<button class="link-action-btn" onclick="deleteDiaryLinkFromFact(' + q(l.target_id) + ', ' + q(m.id) + ')" name="Delete">🗑️</button>'}
            </span>`;
          }

          const apiSource = isIncoming ? l.target_id : m.id;
          const apiTarget = isIncoming ? m.id : l.target_id;
          return `<span class="link-badge" id="link-badge-${m.id}-${l.target_id}">
            <span class="link-content" onclick="selectFact('${l.target_id}')" style="cursor:pointer;">${label}</span>
            ${ro ? '' : '<button class="link-action-btn" onclick="showLinkEdit(' + q(m.id) + ',' + q(l.target_id) + ',' + q(displayRel) + ',' + q(displayName) + ',' + q(apiSource) + ',' + q(apiTarget) + ')" name="Edit">✏️</button>'
              + '<button class="link-action-btn" onclick="deleteLink(' + q(apiSource) + ',' + q(apiTarget) + ',' + q(l.rel) + ')" name="Delete">🗑️</button>'}
          </span>`;
        }).join('')}
      </div>
    </div>`;
  }

  function fillEpProjects(clientId, selectedCtx) {
    const sel = document.getElementById('ep-project');
    if (!sel) return;
    const c = (clientListCache || []).find(x => x.id === (clientId || ''));
    const ctxs = (c && c.contexts) || [];
    const extra = (selectedCtx && !ctxs.some(x => x.id === selectedCtx))
      ? `<option value="${selectedCtx}" selected>⚠️ assigned project</option>` : '';
    sel.innerHTML = `<option value="">— No project —</option>` + extra + ctxs.map(x =>
      `<option value="${x.id}"${x.id === (selectedCtx || '') ? ' selected' : ''}>${escHtml(x.name)}</option>`).join('');
  }
  function fillNewProjects(clientId) {
    const sel = document.getElementById('new-project');
    if (!sel) return;
    const client = (clientListCache || []).find(x => x.id === (clientId || ''));
    sel.innerHTML = '<option value="">— No project —</option>' + ((client && client.contexts) || []).map(x =>
      `<option value="${x.id}">${escHtml(x.name)}</option>`).join('');
  }
  function onNewClientChange() {
    const client = document.getElementById('new-client');
    fillNewProjects(client ? client.value : '');
  }

  function onEpClientChange() {
    const c = document.getElementById('ep-client');
    fillEpProjects(c ? c.value : '', '');
  }

  function fillDeProjects(clientId, selectedCtx) {
    const sel = document.getElementById('de-project');
    if (!sel) return;
    const c = (clientListCache || []).find(x => x.id === (clientId || ''));
    const ctxs = (c && c.contexts) || [];
    const extra = (selectedCtx && !ctxs.some(x => x.id === selectedCtx))
      ? `<option value="${selectedCtx}" selected>⚠️ assigned project</option>` : '';
    sel.innerHTML = `<option value="">— No project —</option>` + extra + ctxs.map(x =>
      `<option value="${x.id}"${x.id === (selectedCtx || '') ? ' selected' : ''}>${escHtml(x.name)}</option>`).join('');
  }

  function onDeClientChange() {
    const c = document.getElementById('de-client');
    fillDeProjects(c ? c.value : '', '');
  }

  async function startFactEdit(id) {
    await ensureClients();
    const m = memories.find(x => x.id === id);
    if (m) renderFactPane(m, true);
  }

  // Hamburger menu for the fact detail pane
  let _factMenuId = null;
  // Same rule as _DIARY_MENU_WRITERS: a read-only record offers no action that
  // would 403. Edit, Reclassify scope and Delete write; Show in Graph, Show on
  // Map, Copy MD and Reload are reads and stay.
  const _FACT_MENU_WRITERS = ['_factMenuEdit', '_factMenuReclassify', '_factMenuDelete', '_factMenuDedup'];
  function _showFactMenu(anchorEl) {
    if (!selectedFactId) return;
    _factMenuId = selectedFactId;
    const m = memories.find(x => x.id === _factMenuId);
    const ro = !!(m && m.readOnly);
    showItemMenu(anchorEl, [
      { icon: '✏️', label: 'Edit',            action: '_factMenuEdit' },
      { icon: '🕸️', label: 'Show in Graph',   action: '_factMenuGraph' },
      { icon: '📍', label: 'Show on Map',     action: '_factMenuMap' },
      { icon: '📋', label: 'Copy MD',         action: '_factMenuCopyMd' },
      { separator: true },
      { icon: '🔄', label: 'Reload',          action: '_factMenuReload' },
      { icon: '🔀', label: 'Reclassify scope', action: '_factMenuReclassify' },
      { icon: '🧹', label: 'Deduplicate…',    action: '_factMenuDedup' },
      { separator: true },
      { icon: '🗑️', label: 'Delete',          action: '_factMenuDelete', danger: true },
    ].filter(it => !ro || it.separator || _FACT_MENU_WRITERS.indexOf(it.action) === -1));
  }
  function _factMenuEdit()       { if (_factMenuId) startFactEdit(_factMenuId); }
  function _factMenuGraph()      { if (_factMenuId) openInGraph(_factMenuId); }
  function _factMenuMap()        { if (_factMenuId) showOnMap(_factMenuId); }
  function _factMenuCopyMd()     { if (_factMenuId) { const m = memories.find(x=>x.id===_factMenuId); if (m) copyFactMd(m); } }
  function _factMenuDelete()     { if (_factMenuId) deleteMemory(_factMenuId); }
  function _factMenuDedup()      { if (_factMenuId) openFactDedup(_factMenuId); }
  async function _factMenuReload() {
    if (!_factMenuId) return;
    try {
      const item = await api.get(`memories/${_factMenuId}`);
      const idx = memories.findIndex(m => m.id === item.id);
      if (idx !== -1) memories[idx] = item; else memories.push(item);
      if (selectedFactId === item.id) renderFactPane(item);
      renderMemories(); renderCategorySidebar();
      toast('🔄 Reloaded');
    } catch(e) { toast('⚠️ Reload failed'); }
  }
  async function _factMenuReclassify() {
    if (!_factMenuId) return;
    toast('🔀 Reclassifying…');
    try {
      const item = await api.post(`memories/${_factMenuId}/reclassify`, {});
      const idx = memories.findIndex(m => m.id === item.id);
      if (idx !== -1) memories[idx] = item; else memories.push(item);
      if (selectedFactId === item.id) renderFactPane(item);
      renderMemories(); renderCategorySidebar();
      toast('✅ Scope updated');
    } catch(e) { toastApiError(e, 'Reclassify failed'); }
  }

  // --- Diary entry hamburger menu ---
  let _diaryMenuId = null;
  // Actions that WRITE. A read-only grant (an entry stamped readOnly by the
  // widened read paths) must not offer them at all — the server refuses each
  // one with a 403, so a button that only ever produces an error toast is
  // worse than no button. Non-mutating actions stay: Copy MD, Show in Graph
  // and Reload are all reads, and Reload is how a grantee picks up a scope
  // change the owner just made.
  const _DIARY_MENU_WRITERS = ['_diaryMenuEdit', '_diaryMenuExtractPeople',
                               '_diaryMenuReclassify', '_diaryMenuDelete'];
  function _showDiaryMenu(anchorEl, entryId) {
    _diaryMenuId = entryId || activeDiaryId;
    if (!_diaryMenuId) return;
    const entry = diaryEntries.find(x => x.id === _diaryMenuId);
    const ro = !!(entry && entry.readOnly);
    showItemMenu(anchorEl, [
      { icon: '✏️', label: 'Edit',                  action: '_diaryMenuEdit' },
      { icon: '📋', label: 'Copy MD',               action: '_diaryMenuCopyMd' },
      { separator: true },
      { icon: '🕸️', label: 'Show in Graph',          action: '_diaryMenuGraph' },
      { icon: '👥', label: 'Extract participants',  action: '_diaryMenuExtractPeople' },
      { icon: '🔄', label: 'Reload',                action: '_diaryMenuReload' },
      { icon: '🔀', label: 'Reclassify scope',      action: '_diaryMenuReclassify' },
      { separator: true },
      { icon: '🗑️', label: 'Delete',                action: '_diaryMenuDelete', danger: true },
    ].filter(it => !ro || it.separator || _DIARY_MENU_WRITERS.indexOf(it.action) === -1));
  }
  function _diaryMenuEdit()   { if (_diaryMenuId) renderDiaryEditMode(_diaryMenuId); }
  function _diaryMenuCopyMd() { if (_diaryMenuId) { const e = diaryEntries.find(x=>x.id===_diaryMenuId); if (e) copyDiaryMd(e); } }
  // A diary entry had no route into the graph at all, so "show on graph" did
  // nothing for one of the two things it can be done from.
  function _diaryMenuGraph()  { if (_diaryMenuId) addToBuildGraph(_diaryMenuId); }
  function _diaryMenuDelete() { if (_diaryMenuId) deleteDiaryEntry(_diaryMenuId); }
  async function _diaryMenuReload() {
    if (!_diaryMenuId) return;
    try {
      const entry = await api.get(`diary/${_diaryMenuId}`);
      const idx = diaryEntries.findIndex(e => e.id === entry.id);
      if (idx !== -1) diaryEntries[idx] = entry; else diaryEntries.unshift(entry);
      if (activeDiaryId === entry.id) renderDiaryEntryView(entry);
      renderDiarySidebar(); renderDiaryMonthPager();
      toast('🔄 Reloaded');
    } catch(e) { toast('⚠️ Reload failed'); }
  }
  async function _diaryMenuReclassify() {
    if (!_diaryMenuId) return;
    toast('🔀 Reclassifying…');
    try {
      const entry = await api.post(`diary/${_diaryMenuId}/reclassify`, {});
      const idx = diaryEntries.findIndex(e => e.id === entry.id);
      if (idx !== -1) diaryEntries[idx] = entry; else diaryEntries.unshift(entry);
      if (activeDiaryId === entry.id) renderDiaryEntryView(entry);
      renderDiarySidebar(); renderDiaryMonthPager();
      toast('✅ Scope updated');
    } catch(e) { toastApiError(e, 'Reclassify failed'); }
  }

  // --- Extract participants modal ---
  function _closePeopleModal() {
    const el = document.getElementById('people-extract-modal');
    if (el) el.remove();
  }

  async function _diaryMenuExtractPeople() {
    if (!_diaryMenuId) return;
    const entryId = _diaryMenuId;

    // Show spinner modal immediately
    _closePeopleModal();
    const overlay = document.createElement('div');
    overlay.id = 'people-extract-modal';
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:2000;display:flex;align-items:center;justify-content:center;';
    overlay.innerHTML = `
      <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;
                  padding:1.5rem 2rem;min-width:340px;max-width:760px;width:94%;max-height:90vh;
                  display:flex;flex-direction:column;box-shadow:0 8px 32px rgba(0,0,0,.3);">
        <div style="font-weight:700;font-size:1rem;margin-bottom:1rem;">👥 Extract participants</div>
        <div id="pem-body" style="font-size:.875rem;color:var(--muted);overflow-y:auto;min-height:0;flex:1;">Extracting names…</div>
        <div id="pem-footer" style="margin-top:1.2rem;display:flex;gap:.5rem;justify-content:flex-end;"></div>
      </div>`;
    overlay.addEventListener('click', e => { if (e.target === overlay) _closePeopleModal(); });
    document.body.appendChild(overlay);

    // Fetch candidates
    let candidates;
    try {
      const result = await api.get(`diary/${entryId}/extract-people`);
      candidates = result.candidates || [];
    } catch(err) {
      document.getElementById('pem-body').textContent = '⚠️ Extraction failed.';
      document.getElementById('pem-footer').innerHTML =
        `<button class="btn btn-ghost btn-sm" onclick="_closePeopleModal()">Close</button>`;
      return;
    }

    if (!candidates.length) {
      document.getElementById('pem-body').innerHTML =
        '<span style="color:var(--muted);">No matching People facts found for names in this entry.</span>';
      document.getElementById('pem-footer').innerHTML =
        `<button class="btn btn-ghost btn-sm" onclick="_closePeopleModal()">Close</button>`;
      return;
    }

    // Build checkbox table
    const rows = candidates.map((c, i) => `
      <tr style="border-bottom:1px solid var(--border);">
        <td style="padding:.4rem .5rem;vertical-align:middle;">
          <input type="checkbox" id="pem-cb-${i}" value="${escHtml(c.id)}"
            ${c.already_linked ? 'disabled' : 'checked'}
            style="cursor:${c.already_linked ? 'default' : 'pointer'};">
        </td>
        <td style="padding:.4rem .5rem;vertical-align:middle;font-weight:600;">
          ${escHtml(c.name)}
          ${c.already_linked ? '<span style="font-size:.7rem;color:var(--muted);margin-left:.3rem;">(already linked)</span>' : ''}
        </td>
        <td style="padding:.4rem .5rem;vertical-align:middle;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;">
          ${Number(c.score || 0).toFixed(2)}
        </td>
        <td style="padding:.4rem .5rem;vertical-align:top;color:var(--muted);font-size:.78rem;max-width:440px;">
          <div class="markdown-body">${marked.parse(c.text || '')}</div>
        </td>
      </tr>`).join('');

    document.getElementById('pem-body').innerHTML = `
      <table style="width:100%;border-collapse:collapse;">
        <thead>
          <tr style="font-size:.7rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);border-bottom:2px solid var(--border);">
            <th style="padding:.3rem .5rem;width:2rem;"></th>
            <th style="padding:.3rem .5rem;text-align:left;">Name</th>
            <th style="padding:.3rem .5rem;text-align:right;">Confidence factor</th>
            <th style="padding:.3rem .5rem;text-align:left;">Summary</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>`;

    document.getElementById('pem-footer').innerHTML = `
      <button class="btn btn-ghost btn-sm" onclick="_closePeopleModal()">Cancel</button>
      <button class="btn btn-primary btn-sm" onclick="_confirmPeopleLink('${entryId}', ${candidates.length})">Link selected</button>`;
  }

  async function _confirmPeopleLink(entryId, count) {
    const selected = [];
    for (let i = 0; i < count; i++) {
      const cb = document.getElementById(`pem-cb-${i}`);
      if (cb && cb.checked && !cb.disabled) selected.push(cb.value);
    }
    if (!selected.length) { toast('No items selected'); return; }
    _closePeopleModal();
    try {
      const entry = await api.post(`diary/${entryId}/extract-people`, { fact_ids: selected });
      const idx = diaryEntries.findIndex(e => e.id === entry.id);
      if (idx !== -1) diaryEntries[idx] = entry; else diaryEntries.unshift(entry);
      if (activeDiaryId === entry.id) renderDiaryEntryView(entry);
      toast(`✅ Linked ${entry._linked || selected.length} participant(s)`);
    } catch(e) { toast('⚠️ Linking failed'); }
  }

  async function saveFactEdit(id) {
    const name = document.getElementById('ep-name').value.trim();
    const text  = document.getElementById('ep-text').value.trim();
    const cat   = document.getElementById('ep-cat').value.trim() || 'General';
    const tags  = document.getElementById('ep-tags').value.trim();
    const extraMeta = getMetaFromEditor();
    if (!text) return;
    try {
      const payload = {name, text, category: cat, tags};
      Object.assign(payload, extraMeta);
      const updated = await api.put('memories/' + id, payload);
      const m = memories.find(x => x.id === id);
      if (m) { m.name = updated.name; m.text = updated.text; m.category = updated.category; m.metadata = updated.metadata; }
      const epClient = document.getElementById('ep-client');
      const epProject = document.getElementById('ep-project');
      if (epClient && epProject) {
        const scope = await api.put('memories/' + id + '/scope', {
          clientId: epClient.value || null,
          contextId: epProject.value || null
        });
        if (m) { m.clientId = scope.clientId; m.clientName = scope.clientName; m.contextId = scope.contextId; m.contextName = scope.contextName; }
      }
      renderMemories();
      renderCategorySidebar();
      renderFactPane(memories.find(x => x.id === id));
      toast('✅ Updated');
    } catch(e) { toast('❌ Failed'); }
  }

  function togglePaneLinkForm(id) {
    const el = document.getElementById('pane-link-form-' + id);
    if (!el) return;
    const opening = el.style.display === 'none';
    el.style.display = opening ? 'flex' : 'none';
    // The form is re-rendered by renderFactPane, so the chosen target lives in
    // the DOM only while the form is. Re-seeding on open means a closed form
    // never comes back holding a target picked in a previous visit -- and
    // re-seeding on *every* open would throw away a pick made a second ago.
    if (opening) {
      _paneLink[id] = { q: '', targetId: null, targetKind: null, results: [], active: 0 };
      const input = document.getElementById('pane-link-q-' + id);
      if (input) input.value = '';
      paneLinkRender(id);
      // Diary entries are linkable targets (db_link_facts handles Fact ->
      // DiaryEntry), and loadDiary is lazy -- the diary tab may never have been
      // opened this session, so the picker would otherwise search an empty
      // list. Fetch them here, once, and re-render when they land.
      ensureDiaryEntries().then(() => {
        const still = document.getElementById('pane-link-form-' + id);
        if (still && still.style.display !== 'none' && !_paneLink[id].targetId) paneLinkSearch(id);
      });
    }
  }

  // --- Link-to-memory picker ---
  //
  // Was a <select> with one <option> per fact, so the only way to find a
  // target was to scroll an unsearchable list, and a fact could only be linked
  // to the alphabetically-adjacent entry. Now a typeahead over `memories`,
  // which the page already holds in full -- so this is instant and needs no
  // endpoint, unlike the diary box's vector search. That is deliberate: a
  // link picker has to resolve to ONE record, and a soft semantic match is a
  // liability when the next action writes a permanent edge.
  //
  // Matching is deliberately the same expression renderMemories() uses, so the
  // same query finds the same thing in both places.
  //
  // Diary entries are candidates too. A fact -> diary link is a real edge (the
  // backend writes MENTIONS from the entry to the fact, and the fact pane
  // already renders it as a 📝 badge), so refusing to offer them here made the
  // most common cross-record link unreachable from the only side that can
  // express a *type* for it. Each candidate carries its kind so the render and
  // the save can tell a Fact from a DiaryEntry: the relationship type is only
  // meaningful for the former.
  const _PANE_LINK_LIMIT = 12;
  let _paneLink = {};

  function _paneLinkState(id) {
    if (!_paneLink[id]) _paneLink[id] = { q: '', targetId: null, targetKind: null, results: [], active: 0 };
    return _paneLink[id];
  }

  function _paneLinkTitle(c) {
    if (c.kind === 'diary') return diaryEntryTitle(c.rec);
    return c.rec.name || (c.rec.text || '').substring(0, 60);
  }

  function _paneLinkBody(c) {
    return (c.kind === 'diary' ? (c.rec.content || '') : (c.rec.text || '')) || '';
  }

  // Same fields the diary sidebar shows, so a query that finds an entry there
  // finds it here: title, body, date, client, project.
  function _paneLinkDiaryHaystack(e) {
    return [diaryEntryTitle(e), e.name || '', e.content || '',
            e.date || '', e.timestamp || '',
            e.clientName || '', e.contextName || ''].join(' ').toLowerCase();
  }

  function _paneLinkSortKey(c) {
    return ((_paneLinkTitle(c) || '') + ' ' + _paneLinkBody(c)).toLowerCase();
  }

  function paneLinkCandidates(id, q) {
    const needle = (q || '').trim().toLowerCase();
    const source = memories.find(x => x.id === id);
    // Anything already joined to this fact by any direction: a second edge of
    // the same type is a duplicate, and the old dropdown offered them freely.
    // This also covers a diary entry already linked to this fact — db_list_
    // memories returns it in source.links as an incoming MENTIONS.
    const linked = new Set((source && source.links || []).map(l => l.target_id));
    linked.add(id);
    const out = [];
    for (const m of memories) {
      if (linked.has(m.id)) continue;
      const name = (m.name || '').toLowerCase();
      if (needle && !m.text.toLowerCase().includes(needle) && !name.includes(needle)
          && !String(m.category || '').toLowerCase().includes(needle)) continue;
      out.push({ kind: 'fact', rec: m });
      if (out.length >= 200) break;
    }
    for (const e of diaryEntries) {
      if (linked.has(e.id)) continue;
      if (needle && !_paneLinkDiaryHaystack(e).includes(needle)) continue;
      out.push({ kind: 'diary', rec: e });
      if (out.length >= 400) break;
    }
    out.sort((a, b) => _paneLinkSortKey(a).localeCompare(_paneLinkSortKey(b)));
    return out.slice(0, _PANE_LINK_LIMIT);
  }

  function paneLinkSearch(id) {
    const st = _paneLinkState(id);
    const input = document.getElementById('pane-link-q-' + id);
    st.q = input ? input.value : '';
    st.results = paneLinkCandidates(id, st.q);
    st.active = 0;
    paneLinkRender(id);
  }

  function paneLinkRender(id) {
    const st = _paneLinkState(id);
    const box = document.getElementById('pane-link-results-' + id);
    const chosen = document.getElementById('pane-link-chosen-' + id);
    const chosenName = document.getElementById('pane-link-chosen-name-' + id);
    const rel = document.getElementById('pane-link-rel-' + id);
    const relNote = document.getElementById('pane-link-relnote-' + id);
    // A diary target is linked with MENTIONS by the server, so asking for a
    // relationship type would be a field the answer is silently discarded from.
    const isDiary = !!(st.targetId && st.targetKind === 'diary');
    if (rel) rel.style.display = isDiary ? 'none' : '';
    if (relNote) relNote.style.display = isDiary ? 'block' : 'none';
    if (chosen) {
      chosen.style.display = st.targetId ? 'flex' : 'none';
      if (st.targetId && chosenName) {
        const c = st.results.find(x => x.rec.id === st.targetId);
        const t = c ? c.rec : (memories.find(x => x.id === st.targetId)
                  || diaryEntries.find(x => x.id === st.targetId));
        chosenName.textContent = t
          ? ((c && _paneLinkTitle(c)) || (t.name || (t.text || t.content || '').substring(0, 60)))
          : st.targetId;
      }
    }
    if (!box) return;
    if (st.targetId) { box.innerHTML = ''; return; }
    if (!st.results.length) {
      box.innerHTML = st.q.trim()
        ? '<p class="empty" style="padding:.5rem .6rem; font-size:.8rem;">No matching memories or diary entries.</p>'
        : '';
      return;
    }
    box.innerHTML = st.results.map((c, i) => {
      const title = _paneLinkTitle(c) || c.rec.id;
      const body = _paneLinkBody(c).replace(/\s+/g, ' ').trim();
      const kindLine = c.kind === 'diary'
        ? `📓 Diary${c.rec.date ? ' · ' + c.rec.date : (c.rec.timestamp ? ' · ' + String(c.rec.timestamp).slice(0, 10) : '')}`
        : `🗂️ Memory${c.rec.category ? ' · ' + c.rec.category : ''}`;
      return `<div class="pane-link-result${i === st.active ? ' active' : ''}" onclick="paneLinkPick('${id}', '${c.rec.id}', '${c.kind}')">
        <div>${escHtml(title)}</div>
        <div class="result-snippet">${escHtml(kindLine)}</div>
        ${body ? `<div class="result-snippet">${escHtml(body.substring(0, 70))}…</div>` : ''}
      </div>`;
    }).join('');
  }

  function paneLinkPick(id, targetId, kind) {
    const st = _paneLinkState(id);
    st.targetId = targetId;
    st.targetKind = kind || null;
    st.q = '';
    st.results = [];
    const input = document.getElementById('pane-link-q-' + id);
    if (input) input.value = '';
    paneLinkRender(id);
  }

  function paneLinkClear(id) {
    const st = _paneLinkState(id);
    st.targetId = null;
    st.targetKind = null;
    const input = document.getElementById('pane-link-q-' + id);
    if (input) { input.value = ''; input.focus(); }
    paneLinkSearch(id);
  }

  function paneLinkKeys(id, ev) {
    const st = _paneLinkState(id);
    if (st.targetId) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (!st.results.length) return;
      const n = st.results.length;
      st.active = (st.active + (ev.key === 'ArrowDown' ? 1 : n - 1)) % n;
      paneLinkRender(id);
    } else if (ev.key === 'Enter') {
      const pick = st.results[st.active];
      if (pick) { ev.preventDefault(); paneLinkPick(id, pick.rec.id, pick.kind); }
    } else if (ev.key === 'Escape') {
      const input = document.getElementById('pane-link-q-' + id);
      if (input && input.value) { input.value = ''; paneLinkSearch(id); }
    }
  }

  async function copyToClipboard(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast('📋 Copied to clipboard');
    } catch(e) {
      // Fallback for older browsers
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      toast('📋 Copied to clipboard');
    }
  }

  function copyFactMd(m) {
    const lines = [];
    lines.push('# ' + (m.name || 'Unnamed'));
    lines.push('');
    if (m.category) lines.push('**Category:** ' + m.category);
    // A record visible only through a related project carries no client or
    // project name at all — the server blanked them — so nothing leaks into
    // the clipboard either.
    if (m.clientName) lines.push('**Client:** ' + m.clientName);
    if (m.contextName) lines.push('**Project:** ' + m.contextName);
    if (m.category || m.clientName || m.contextName) lines.push('');
    lines.push(m.text || '');
    const meta = m.metadata || {};
    const skipKeys = new Set(['tags', 'aliases']);
    const metaRows = Object.entries(meta).filter(([k]) => !skipKeys.has(k));
    if (metaRows.length) {
      lines.push('');
      lines.push('---');
      metaRows.forEach(([k, v]) => lines.push('**' + k + ':** ' + v));
    }
    const tags = (m.metadata && m.metadata.tags) ? m.metadata.tags.split(',').map(t => t.trim()).filter(Boolean) : [];
    if (tags.length) { lines.push(''); lines.push('Tags: ' + tags.map(t => '#' + t).join(' ')); }
    copyToClipboard(lines.join('\n'));
  }

  function copyDiaryMd(entry) {
    const lines = [];
    lines.push('# ' + (entry.name || diaryEntryTitle(entry)));
    lines.push('');
    lines.push('**Date:** ' + (entry.timestamp || entry.date || ''));
    if (entry.clientName) lines.push('**Client:** ' + entry.clientName);
    if (entry.contextName) lines.push('**Project:** ' + entry.contextName);
    lines.push('');
    lines.push(entry.content || '');
    const mentions = (entry.mentions || []);
    if (mentions.length) {
      lines.push('');
      lines.push('---');
      lines.push('**Linked facts:** ' + mentions.map(m => m.name || m.text || m.id).join(', '));
    }
    copyToClipboard(lines.join('\n'));
  }

  async function savePaneLink(id) {
    const st = _paneLinkState(id);
    const isDiary = st.targetKind === 'diary';
    const relInput = document.getElementById('pane-link-rel-' + id);
    // db_link_facts ignores the relationship type on a Fact -> DiaryEntry link
    // (it MERGEs MENTIONS from the entry to the fact), so requiring one here
    // would block the link on a field the server does not use.
    const relType = isDiary ? 'MENTIONS' : (relInput ? relInput.value.trim() : '');
    if (!st.targetId) { toastApiError({detail:'Pick a memory or diary entry from the search results first.'}, 'Relationship type required'); return; }
    if (!relType) { toastApiError({detail:'Relationship type required.'}, 'Relationship type required'); return; }
    try {
      await api.post('memories/link', {sourceId: id, targetId: st.targetId, relType});
      toast('🔗 Linked');
      _paneLink[id] = { q: '', targetId: null, targetKind: null, results: [], active: 0 };
      await loadMemories();
      const m = memories.find(x => x.id === id);
      if (m) renderFactPane(m);
    } catch(e) { toastApiError(e, 'Error linking'); }
  }

  function showLinkEdit(badgeSource, badgeTarget, relType, targetLabel, apiSource, apiTarget) {
    const badge = document.getElementById('link-badge-' + badgeSource + '-' + badgeTarget);
    if (!badge) return;

    badge.innerHTML = `
      <form class="link-edit-form" onsubmit="event.preventDefault(); saveLinkEdit('${apiSource}', '${apiTarget}', '${escHtml(relType)}')">
        <input id="edit-rel-${apiSource}-${apiTarget}" value="${escHtml(relType)}" placeholder="Relationship">
        <button type="submit" name="Save" style="color: var(--success);">✓</button>
        <button type="button" onclick="deleteLink('${apiSource}', '${apiTarget}', '${escHtml(relType)}')" name="Delete" style="color: var(--danger);">🗑️</button>
        <button type="button" onclick="cancelLinkEdit('${badgeSource}', '${badgeTarget}', '${escHtml(relType)}', '${escHtml(targetLabel)}', '${apiSource}', '${apiTarget}')" name="Cancel" style="color: var(--muted);">✕</button>
      </form>
    `;
  }

  async function saveLinkEdit(apiSource, apiTarget, oldRelType) {
    const newRelType = document.getElementById('edit-rel-' + apiSource + '-' + apiTarget).value.trim();
    if (!newRelType) { toast('⚠️ Relationship type required'); return; }

    try {
      await api.delete('memories/link', {sourceId: apiSource, targetId: apiTarget, relType: oldRelType});
      await api.post('memories/link', {sourceId: apiSource, targetId: apiTarget, relType: newRelType});
      toast('✅ Link updated');
      await loadMemories();
      const m = memories.find(x => x.id === apiSource);
      if (m && selectedFactId === apiSource) renderFactPane(m);
    } catch(e) { toast('❌ Error updating link'); }
  }

  async function deleteLink(apiSource, apiTarget, relType) {
    if (!confirm('Delete this link?')) return;
    try {
      await api.delete('memories/link', {sourceId: apiSource, targetId: apiTarget, relType});
      toast('🗑️ Link deleted');
      await loadMemories();
      const m = memories.find(x => x.id === apiSource);
      if (m && selectedFactId === apiSource) renderFactPane(m);
    } catch(e) { toast('❌ Error deleting link'); }
  }

  async function deleteDiaryLinkFromFact(diaryId, factId) {
    if (!confirm('Remove this link?')) return;
    try {
      await api.delete('diary/' + diaryId + '/link/' + factId);
      toast('🗑️ Link removed');
      await loadMemories();
      const m = memories.find(x => x.id === factId);
      if (m && selectedFactId === factId) renderFactPane(m);
    } catch(e) { toast('❌ Error removing link'); }
  }

  function cancelLinkEdit(badgeSource, badgeTarget, relType, targetLabel, apiSource, apiTarget) {
    const badge = document.getElementById('link-badge-' + badgeSource + '-' + badgeTarget);
    if (!badge) return;
    badge.innerHTML = `
      <span class="link-content" onclick="selectFact('${badgeTarget}')" style="cursor:pointer;">🔗 ${escHtml(relType)} → ${escHtml(targetLabel)}</span>
      <button class="link-action-btn" onclick="showLinkEdit('${badgeSource}', '${badgeTarget}', '${escHtml(relType)}', '${escHtml(targetLabel)}', '${apiSource}', '${apiTarget}')" name="Edit link">✏️</button>
      <button class="link-action-btn" onclick="deleteLink('${apiSource}', '${apiTarget}', '${escHtml(relType)}')" name="Delete link">🗑️</button>
    `;
  }

  function jumpToMemory(targetId) {
    switchTab('memories');
    const m = memories.find(x => x.id === targetId);
    if (m && typeof activeCategory !== 'undefined' && activeCategory !== null && activeCategory !== m.category) {
      if (typeof setCategory === 'function') setCategory(null);
      else activeCategory = null;
    }
    document.getElementById('search-query').value = '';
    activeLetterFilter = null;
    renderMemories();
    renderAlphabetFilter();
    setTimeout(() => selectFact(targetId), 100);
  }

  // A vis focus() lands the node at canvas-centre + offset.x, so a negative x
  // offset shifts it LEFT. The selected item goes on the left quarter of the
  // canvas, leaving the right side for its connected nodes.
  function graphLeftFocusOffset() {
    const el = document.getElementById('graph-container');
    const w = (el && el.clientWidth) || 0;
    return { x: -Math.round(w * 0.25), y: 0 };
  }

  async function openInGraph(id) {
    switchTab('graph');
    if (!graphLoaded) await loadGraph();

    // Wait for network to initialize and stabilize
    const waitForNetwork = () => {
      return new Promise(resolve => {
        const check = () => {
          if (network && network._stabilized) {
            resolve();
          } else {
            setTimeout(check, 200);
          }
        };
        check();
      });
    };

    await waitForNetwork();
    if (!network) {
      toast('⚠️ Graph did not load');
      return;
    }
    // Focusing an id that is not in the DataSet silently does nothing, so the
    // tab changed and the canvas looked identical -- which reads as "the button
    // did not work". Say which filter is responsible instead.
    if (!graphData.nodes.get(id)) {
      toast('⚠️ Not in the current graph — it is outside the selected client / project / categories');
      return;
    }
    // The detail pane is a flex sibling: revealing it narrows the canvas, the
    // width-only ResizeObserver refits, and a fit() that lands while the focus
    // animation runs overrides it. Show the pane first, then let the refit
    // settle before the animated focus starts.
    showGraphItemPanel(id);
    setTimeout(function () {
      network.focus(id, { scale: 1.5, offset: graphLeftFocusOffset(), animation: { duration: 1000, easingFunction: 'easeInOutQuad' } });
      network.selectNodes([id]);
    }, 120);
  }

  // ---- Graph detail panel ------------------------------------------------
  // A read-only preview of the selected Fact / DiaryEntry, rendered from the
  // record (not the node): the vis node only carries a truncated name.

  let _graphPanelToken = 0;
  let _graphPanelRecord = null;   // { id, isDiary } for the footer Open button

  function hideGraphItemPanel() {
    _graphPanelToken++;             // a fetch in flight must not resurrect it
    _graphPanelRecord = null;
    const pane = document.getElementById('graph-detail-pane');
    if (pane) pane.hidden = true;
  }

  function openGraphPanelRecord() {
    const r = _graphPanelRecord;
    if (!r) return;
    if (r.isDiary) { switchTab('diary'); selectDiaryEntry(r.id); }
    else jumpToMemory(r.id);
  }

  async function showGraphItemPanel(id) {
    const pane = document.getElementById('graph-detail-pane');
    if (!pane) return;
    const token = ++_graphPanelToken;
    _graphPanelRecord = null;

    // Scope / category nodes have no record behind them — hide, don't error.
    const nodeType = graphRawLabelById[id];
    if (nodeType && nodeType !== 'Fact' && nodeType !== 'DiaryEntry') {
      pane.hidden = true;
      return;
    }

    let isDiary = (nodeType === 'DiaryEntry');
    let rec = null;
    if (!isDiary) rec = memories.find(m => m.id === id) || null;
    if (!rec && nodeType !== 'Fact') {
      await ensureDiaryEntries();   // cached; covers diary nodes the loaded graph never saw
      rec = diaryEntries.find(e => e.id === id) || null;
      if (rec) isDiary = true;
    }
    if (!rec && nodeType !== 'DiaryEntry') {
      try { rec = await api.get('memories/' + id); } catch (e) {}
    }
    if (!rec) {
      try { rec = await api.get('diary/' + id); if (rec) isDiary = true; } catch (e) {}
    }
    if (token !== _graphPanelToken) return;   // a newer click owns the pane

    if (!rec) {
      const visNode = graphData && graphData.nodes ? graphData.nodes.get(id) : null;
      if (!nodeType && visNode) { pane.hidden = true; return; }   // build-mode scope node
      pane.hidden = false;
      pane.innerHTML = '<p class="empty" style="padding:.4rem 0;">Could not load this record.</p>';
      return;
    }

    pane.hidden = false;
    _graphPanelRecord = { id: id, isDiary: isDiary };
    const title = isDiary ? diaryEntryTitle(rec) : (rec.name || 'Untitled');
    let html = '<div style="display:flex; align-items:center; justify-content:space-between; gap:.5rem;">'
      + '<span style="font-size:.72rem; font-weight:700; letter-spacing:.4px; color:var(--muted);">'
      + (isDiary ? '📓 DIARY ENTRY' : '📌 MEMORY') + '</span>'
      + '<button class="btn btn-ghost btn-sm" onclick="hideGraphItemPanel()" title="Close panel">✕</button></div>';
    html += '<h4>' + escHtml(title) + '</h4>';

    if (isDiary && rec.timestamp) {
      const parts = String(rec.timestamp).split('T');
      html += '<div class="gdp-meta">' + escHtml(parts[0])
        + (parts[1] ? ' · ' + escHtml(parts[1].substring(0, 5)) : '') + '</div>';
    }
    if (!isDiary && rec.category) {
      html += '<div class="gdp-meta">' + escHtml(rec.category) + '</div>';
    }

    // Scope chips, read-only. A shared record reachable only through a related
    // target must not render the owner's private scope names — same rule as
    // the Memories/Diary panes.
    if (rec.primaryScopeHidden) {
      html += '<div style="margin-bottom:.4rem;"><span class="chip">🏢 (private)</span>'
        + (rec.contextName ? ' <span class="chip">📁 (private)</span>' : '') + '</div>';
    } else if (rec.clientName || rec.contextName) {
      html += '<div style="margin-bottom:.4rem;">'
        + (rec.clientName ? '<span class="chip">🏢 ' + escHtml(rec.clientName) + '</span> ' : '')
        + (rec.contextName ? '<span class="chip">📁 ' + escHtml(rec.contextName) + '</span>' : '')
        + '</div>';
    }

    if (!isDiary && rec.metadata && rec.metadata.tags && rec.metadata.tags.length) {
      html += '<div style="margin-bottom:.4rem;">'
        + rec.metadata.tags.map(t => '<span class="chip">🏷️ ' + escHtml(t) + '</span>').join(' ')
        + '</div>';
    }

    const body = isDiary ? (rec.content || '') : (rec.text || '');
    if (body) html += '<div class="markdown-body">' + marked.parse(body) + '</div>';

    if (isDiary && rec.mentions && rec.mentions.length) {
      html += '<div class="gdp-meta" style="margin-top:.6rem;">Linked memories</div><div>'
        + rec.mentions.map(m =>
          '<span class="chip" style="cursor:pointer;" onclick="jumpToMemory(\'' + escHtml(m.id) + '\')">📌 '
          + escHtml(m.name || 'Untitled') + '</span>').join(' ')
        + '</div>';
    }

    html += '<div class="gdp-footer"><button class="btn btn-sm" onclick="openGraphPanelRecord()">Open ↗</button></div>';
    pane.innerHTML = html;
    pane.scrollTop = 0;
  }

  async function saveEdit(id) {
    // Legacy shim — now handled by saveFactEdit
    await saveFactEdit(id);
  }

  async function addMemory() {
    const name = document.getElementById('new-name').value.trim();
    const text = document.getElementById('new-text').value.trim();
    const cat  = document.getElementById('new-category').value.trim() || 'General';
    const tags = document.getElementById('new-tags').value.trim();
    if (!text) return;
    try {
      const m = await api.post('memories', {name, text, category: cat, tags});
      memories.push(m);
      renderCategorySidebar();
      renderMemories();
      renderAlphabetFilter();
      // Select the newly created fact in the detail pane
      setTimeout(() => selectFact(m.id), 50);
      toast('✅ Saved');
    } catch(e) { toast('❌ Error'); }
  }

  async function deleteMemory(id) {
    if (!confirm('Delete?')) return;
    try {
      await api.delete('memories/' + id);
      memories = memories.filter(m => m.id !== id);
      if (selectedFactId === id) clearFactPane();
      renderMemories();
      renderCategorySidebar();
      toast('🗑️ Deleted');
    } catch(e) { toast('❌ Error'); }
  }

  // Facts can link to diary entries, so the fact pane's link picker needs the
  // diary list even when the diary tab has never been opened (loadDiary is
  // lazy). This fetches it WITHOUT loadDiary's side effects -- that one selects
  // an entry and re-renders three diary panes, which is not the caller's
  // business -- and it de-duplicates concurrent calls, since opening the picker
  // on several facts in a row would otherwise re-fetch the same vault.
  let _diaryEntriesPromise = null;
  function ensureDiaryEntries() {
    if (diaryEntries.length) return Promise.resolve(diaryEntries);
    if (!_diaryEntriesPromise) {
      _diaryEntriesPromise = api.get('diary')
        .then(list => { diaryEntries = list || []; return diaryEntries; })
        .catch(() => diaryEntries)
        .finally(() => { _diaryEntriesPromise = null; });
    }
    return _diaryEntriesPromise;
  }

  async function loadDiary() {
    try {
      diaryEntries = await api.get('diary');
      if (!diaryMonthYear) {
        diaryMonthYear = null; // reset to current month only if not loaded from state
      }
      document.getElementById('diary-search-input').value = diarySearchQuery;
      renderDiaryMonthPager();
      renderDiarySidebar();
      renderGraphCategorySidebar();
      if (activeDiaryId && diaryEntries.some(e => e.id === activeDiaryId)) {
        selectDiaryEntry(activeDiaryId);
      } else if (diaryEntries.length) {
        selectDiaryEntry(diaryEntries[0].id);
      }
    }
    catch(e) { document.getElementById('diary-dates-list').innerHTML = '<p class="empty">⚠️ Error</p>'; }
  }

  let diarySearchTimer = null;

  function onDiarySearch(q) {
    clearTimeout(diarySearchTimer);
    diarySearchQuery = q.trim();
    saveSessionState();
    if (!diarySearchQuery) {
      renderDiaryMonthPager();
      renderDiarySidebar();
      return;
    }
    renderDiarySidebar();
    diarySearchTimer = setTimeout(() => runDiaryVectorSearch(diarySearchQuery), 400);
  }

  function parseDateQuery(q) {
    const trimmed = q.trim().toLowerCase();
    const months = ['january','february','march','april','may','june','july','august','september','october','november','december'];
    const monthsShort = ['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'];

    // Pattern: YYYY-MM-DD (e.g., "2026-05-15")
    const ymdMatch = trimmed.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (ymdMatch) {
      return { year: ymdMatch[1], month: parseInt(ymdMatch[2]), day: parseInt(ymdMatch[3]) };
    }

    // Pattern: YYYY-MM-DD HH:MM (e.g., "2026-05-15 14:30")
    const ymdTimeMatch = trimmed.match(/^(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$/);
    if (ymdTimeMatch) {
      return { year: ymdTimeMatch[1], month: parseInt(ymdTimeMatch[2]), day: parseInt(ymdTimeMatch[3]), hour: parseInt(ymdTimeMatch[4]), minute: parseInt(ymdTimeMatch[5]) };
    }

    // Pattern: YYYY-MM (e.g., "2026-05", "2026-5")
    const ymMatch = trimmed.match(/^(\d{4})-(\d{1,2})$/);
    if (ymMatch) {
      return { year: ymMatch[1], month: parseInt(ymMatch[2]) };
    }

    // Pattern: Year only (e.g., "2026")
    if (/^\d{4}$/.test(trimmed)) {
      return { year: trimmed };
    }

    // Pattern: "Month Day, Year" (e.g., "May 15, 2026", "May 15 2026")
    for (let i = 0; i < months.length; i++) {
      const mdRe = new RegExp('^' + months[i] + '\\s+(\\d{1,2}),?\\s+(\\d{4})$', 'i');
      const m = trimmed.match(mdRe);
      if (m) return { year: m[2], month: i + 1, day: parseInt(m[1]) };
    }
    for (let i = 0; i < monthsShort.length; i++) {
      const mdRe = new RegExp('^' + monthsShort[i] + '\\s+(\\d{1,2}),?\\s+(\\d{4})$', 'i');
      const m = trimmed.match(mdRe);
      if (m) return { year: m[2], month: i + 1, day: parseInt(m[1]) };
    }

    // Pattern: "Day Month Year" (e.g., "15 May 2026", "15th May 2026")
    for (let i = 0; i < months.length; i++) {
      const dmRe = new RegExp('^(\\d{1,2})(?:st|nd|rd|th)?\\s+' + months[i] + '\\s+(\\d{4})$', 'i');
      const m = trimmed.match(dmRe);
      if (m) return { year: m[2], month: i + 1, day: parseInt(m[1]) };
    }
    for (let i = 0; i < monthsShort.length; i++) {
      const dmRe = new RegExp('^(\\d{1,2})(?:st|nd|rd|th)?\\s+' + monthsShort[i] + '\\s+(\\d{4})$', 'i');
      const m = trimmed.match(dmRe);
      if (m) return { year: m[2], month: i + 1, day: parseInt(m[1]) };
    }

    // Pattern: "Month Year" (e.g., "May 2026")
    for (let i = 0; i < months.length; i++) {
      const monthRe = new RegExp('^' + months[i] + '\\s+(\\d{4})$', 'i');
      const m = trimmed.match(monthRe);
      if (m) return { year: m[1], month: i + 1 };
    }
    for (let i = 0; i < monthsShort.length; i++) {
      const monthRe = new RegExp('^' + monthsShort[i] + '\\s+(\\d{4})$', 'i');
      const m = trimmed.match(monthRe);
      if (m) return { year: m[1], month: i + 1 };
    }

    // Pattern: "Month" (current year, e.g., "May")
    const currentYear = new Date().getFullYear().toString();
    for (let i = 0; i < months.length; i++) {
      if (trimmed === months[i]) return { year: currentYear, month: i + 1 };
    }
    for (let i = 0; i < monthsShort.length; i++) {
      if (trimmed === monthsShort[i]) return { year: currentYear, month: i + 1 };
    }

    return null;
  }

  function matchesDatePattern(dateStr, pattern) {
    if (!dateStr) return false;
    const d = new Date(dateStr);
    if (isNaN(d.getTime())) return false;
    const year = d.getFullYear().toString();
    const month = (d.getMonth() + 1).toString();
    const day = d.getDate().toString();
    const hour = d.getHours().toString();
    const minute = d.getMinutes().toString();
    if (pattern.year && year !== pattern.year) return false;
    if (pattern.month && month !== pattern.month.toString()) return false;
    if (pattern.day && day !== pattern.day.toString()) return false;
    if (pattern.hour !== undefined && hour !== pattern.hour.toString()) return false;
    if (pattern.minute !== undefined && minute !== pattern.minute.toString()) return false;
    return true;
  }

  async function runDiaryVectorSearch(q) {
    if (!q.trim()) return;
    try {
      const results = await api.get('diary/search?q=' + encodeURIComponent(q) + '&limit=20');
      renderDiarySearchResults(results, q);
    } catch(e) { /* keep showing client-side results */ }
  }

  function renderDiarySearchResults(results, q) {
    const el = document.getElementById('diary-dates-list');
    // Enrich with clientId from local cache so memPassesScope can filter correctly.
    const nameToId = {};
    (clientListCache || []).forEach(c => { nameToId[c.name] = c.id; });
    const filtered = results.filter(entry => {
      if (entry.clientName && !entry.clientId) entry.clientId = nameToId[entry.clientName] || null;
      return memPassesScope(entry);
    });
    if (!filtered.length) {
      el.innerHTML = '<p class="empty" style="padding:.75rem 1rem; font-size:.85rem;">No results.</p>';
      setDiaryListCount(0);
      return;
    }
    setDiaryListCount(filtered.length);
    el.innerHTML = filtered.map(entry => {
      const name = diaryEntryTitle(entry);
      const snippet = (entry.content || '').replace(/#+\s[^\n]*/g, '').replace(/\s+/g, ' ').trim().substring(0, 60);
      return `<div class="diary-date-item" onclick="selectDiaryEntry('${entry.id}')">
        <div class="diary-item-date">📅 ${entry.date}</div>
        <div class="diary-item-name">${escHtml(name)}</div>
        ${snippet ? `<div style="font-size:.75rem;color:var(--muted);margin-top:.2rem;">${escHtml(snippet)}…</div>` : ''}
      </div>`;
    }).join('');
  }

  // Extract the first ## heading from entry content as a display name
  function diaryEntryTitle(entry) {
    if (entry.name && entry.name !== "Unnamed Entry") return entry.name;
    const m = (entry.content || '').match(/^##\s+(.+)/m);
    if (m) return m[1].replace(/\s*—\s*\d{4}-\d{2}-\d{2}.*$/, '').trim();
    // fallback: first non-empty line stripped of markdown
    const first = (entry.content || '').split('\n').find(l => l.trim());
    return first ? first.replace(/^#+\s*/, '').trim().substring(0, 50) : '(no name)';
  }

  function setDiaryListCount(shown, total) {
    const el = document.getElementById('diary-list-count');
    if (!el) return;
    el.textContent = (total !== undefined && shown !== total)
      ? `${shown} of ${total}`
      : `${shown}`;
  }

  function renderDiarySidebar() {
    const el = document.getElementById('diary-dates-list');
    if (!diaryEntries.length) {
      el.innerHTML = '<p class="empty">No entries.</p>';
      setDiaryListCount(0, 0);
      return;
    }

    let filtered;
    if (diarySearchQuery) {
      filtered = [...diaryEntries];
      const lower = diarySearchQuery.toLowerCase();
      const datePattern = parseDateQuery(diarySearchQuery);
      filtered = filtered.filter(e => {
        const name = (e.name || '').toLowerCase();
        const content = (e.content || '').toLowerCase();
        const matchesText = name.includes(lower) || content.includes(lower) || e.date.includes(lower);
        const matchesDate = datePattern && matchesDatePattern(e.date, datePattern);
        return (matchesText || matchesDate) && memPassesScope(e);
      });
    } else {
      if (selectedDiaryDate) {
        // Day selected: show only entries for that date
        filtered = diaryEntries.filter(e => e.date === selectedDiaryDate && memPassesScope(e));
      } else if (selectedMonth) {
        // Month selected: show all entries in that month
        filtered = diaryEntries.filter(e => e.date && e.date.startsWith(selectedMonth) && memPassesScope(e));
      } else {
        // Nothing selected: show all entries across all months, reverse order
        filtered = diaryEntries.filter(e => memPassesScope(e));
      }
    }

    const sorted = [...filtered].sort((a, b) => (b.timestamp || b.date || '').localeCompare(a.timestamp || a.date || ''));

    /* Lazy-load: keep the full sorted array, render only the first batch */
    diaryVisible = sorted;
    diaryRendered = LAZY_BATCH;
    if (activeDiaryId) {
      const selIdx = sorted.findIndex(e => e.id === activeDiaryId);
      if (selIdx >= diaryRendered) diaryRendered = selIdx + 1;
    }
    // The header says how much the current month/search narrowed things to,
    // which is the one number the list itself cannot show.
    setDiaryListCount(filtered.length, diaryEntries.length);
    renderDiarySidebarBatch();
  }

  function renderDiarySidebarBatch() {
    const el = document.getElementById('diary-dates-list');
    if (diaryObserver) { diaryObserver.disconnect(); diaryObserver = null; }
    const slice = diaryVisible.slice(0, diaryRendered);
    const grouped = {};
    slice.forEach(entry => {
      const dateKey = entry.date || 'Unknown';
      if (!grouped[dateKey]) grouped[dateKey] = [];
      grouped[dateKey].push(entry);
    });

    const sortedDates = Object.keys(grouped).sort((a, b) => b.localeCompare(a));

    let html = sortedDates.map(date => `
      <div class="diary-date-group">
        <div class="diary-date-group-label">📅 ${formatDateDisplay(date)}</div>
      </div>
      ${grouped[date].map(entry => {
        const name = diaryEntryTitle(entry);
        const time = entry.timestamp && entry.timestamp.includes('T') ? entry.timestamp.split('T')[1].substring(0, 5) : '';
        return `<div class="diary-date-item ${entry.id === activeDiaryId ? 'active' : ''}" onclick="selectDiaryEntry('${entry.id}')">
          <div class="diary-item-date">${time ? '🕐 ' + time : ''}</div>
          <div class="diary-item-name">${escHtml(name)}</div>
        </div>`;
      }).join('')}
    `).join('');
    if (diaryRendered < diaryVisible.length) {
      html += `<div id="diary-sentinel" class="lazy-sentinel">Loading more… (${diaryVisible.length - diaryRendered} remaining)</div>`;
    }
    el.innerHTML = html;
    if (diaryRendered < diaryVisible.length) {
      const sentinel = document.getElementById('diary-sentinel');
      const root = el;  // #diary-dates-list is the scroll container
      diaryObserver = new IntersectionObserver(entries => {
        if (entries.some(e => e.isIntersecting)) {
          diaryRendered += LAZY_BATCH;
          renderDiarySidebarBatch();
          saveSessionState();
        }
      }, { root });
      if (sentinel) diaryObserver.observe(sentinel);
    }
  }

  // Local YYYY-MM-DD (toISOString is UTC and shifts the day in UTC+x zones)
  function localDateStr(d) {
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function formatDateDisplay(dateStr) {
    const d = new Date(dateStr);
    if (isNaN(d.getTime())) return dateStr;
    const today = new Date();
    const yesterday = new Date(today);
    yesterday.setDate(yesterday.getDate() - 1);
    if (dateStr === localDateStr(today)) return 'Today';
    if (dateStr === localDateStr(yesterday)) return 'Yesterday';
    return d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
  }

  function getDiaryMonthYear() {
    if (!diaryMonthYear) {
      const now = new Date();
      diaryMonthYear = { year: now.getFullYear(), month: now.getMonth() + 1 };
    }
    return diaryMonthYear;
  }

  function prevMonth() {
    const my = getDiaryMonthYear();
    my.month -= 1;
    if (my.month < 1) { my.month = 12; my.year -= 1; }
    diaryMonthYear = my;
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();
  }

  function nextMonth() {
    const my = getDiaryMonthYear();
    my.month += 1;
    if (my.month > 12) { my.month = 1; my.year += 1; }
    diaryMonthYear = my;
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();
  }

  function goToToday() {
    const now = new Date();
    diaryMonthYear = { year: now.getFullYear(), month: now.getMonth() + 1 };
    const todayStr = localDateStr(now);
    const hasToday = diaryEntries.some(e => e.date === todayStr && memPassesScope(e));
    if (hasToday) {
      selectedDiaryDate = todayStr;
      selectedMonth = null;
    } else {
      selectedDiaryDate = null;
      selectedMonth = todayStr.substring(0, 7); // "YYYY-MM"
    }
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();
  }

  function onDiaryMonthClick() {
    const my = getDiaryMonthYear();
    const monthPrefix = `${my.year}-${String(my.month).padStart(2, '0')}`;
    if (selectedMonth === monthPrefix) {
      // Toggle off — deselect both month and day, show all entries
      selectedMonth = null;
      selectedDiaryDate = null;
    } else {
      selectedMonth = monthPrefix;
      selectedDiaryDate = null;
    }
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();
  }

  function onDiaryDateClick(dateStr) {
    if (selectedDiaryDate === dateStr) {
      // Deselect day but keep month selected
      selectedDiaryDate = null;
      const my = getDiaryMonthYear();
      selectedMonth = `${my.year}-${String(my.month).padStart(2, '0')}`;
    } else {
      selectedDiaryDate = dateStr;
      selectedMonth = null;
    }
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();
  }

  function renderDiaryMonthPager() {
    const my = getDiaryMonthYear();
    const monthNames = ['January','February','March','April','May','June','July','August','September','October','November','December'];
    const labelEl = document.getElementById('diary-month-label');
    labelEl.textContent = `${monthNames[my.month - 1]} ${my.year}`;
    labelEl.classList.toggle('active', selectedMonth !== null);

    const monthPrefix = `${my.year}-${String(my.month).padStart(2, '0')}`;
    const datesInMonth = [...new Set(
      diaryEntries
        .filter(e => e.date && e.date.startsWith(monthPrefix) && memPassesScope(e))
        .map(e => e.date)
    )];

    const numDays = new Date(my.year, my.month, 0).getDate();
    const firstDow = new Date(my.year, my.month - 1, 1).getDay(); // 0=Sun
    const dowLabels = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];

    const el = document.getElementById('diary-month-dates');
    const cells = [];

    cells.push('<div class="dow-row">' + dowLabels.map(d => '<span class="dow-label">' + d + '</span>').join('') + '</div>');

    for (let pad = 0; pad < firstDow; pad++) {
      cells.push('<span class="date-cell empty"></span>');
    }

    for (let day = 1; day <= numDays; day++) {
      const dateStr = monthPrefix + '-' + String(day).padStart(2, '0');
      const hasEntry = datesInMonth.includes(dateStr);
      const active = dateStr === selectedDiaryDate ? ' active' : '';
      if (hasEntry) {
        cells.push(`<button class="date-cell date-btn${active}" onclick="onDiaryDateClick('${dateStr}')">${day}</button>`);
      } else {
        cells.push(`<span class="date-cell date-disabled">${day}</span>`);
      }
    }

    el.innerHTML = cells.join('');
  }

  function selectDiaryEntry(id) {
    activeDiaryId = id;
    let entry = diaryEntries.find(e => e.id === id);
    if (entry && entry.date) {
      const parts = entry.date.split('-');
      diaryMonthYear = { year: parseInt(parts[0]), month: parseInt(parts[1]) };
      // Only update filter state if already in a filtered view; preserve all-entries state
      if (selectedDiaryDate !== null || selectedMonth !== null) {
        selectedDiaryDate = entry.date;
        selectedMonth = null;
      }
    }
    renderDiaryMonthPager();
    renderDiarySidebar();
    saveSessionState();

    document.getElementById('diary-editor').style.display = 'none';
    document.getElementById('diary-viewer').style.display = 'block';

    const viewEl = document.getElementById('diary-view-content');
    if (!entry) {
      viewEl.innerHTML = '<p class="empty">Entry not found. Reloading...</p>';
      loadDiary().then(() => {
        entry = diaryEntries.find(e => e.id === id);
        if (entry) {
          renderDiaryEntryView(entry);
        } else {
          viewEl.innerHTML = '<p class="empty">Entry not found. It may have been deleted.</p>';
        }
      });
      return;
    }

    renderDiaryEntryView(entry);
  }

  function renderDiaryEntryView(entry) {
    const viewEl = document.getElementById('diary-view-content');
    viewEl.classList.remove('empty');
    viewEl.innerHTML = renderDiaryViewMode(entry);
    renderDiaryMetaDisplay(entry);
    renderDiaryDeliverables(entry);
    renderDiaryActions(entry);
  }

  // The artifact a meeting produced is evidence about that meeting, so the
  // badge belongs on the entry rather than only in the client panel. It is
  // fetched separately because the register is a different node type: a diary
  // list that carried every artifact inline would be a join in the renderer.
  async function renderDiaryDeliverables(entry) {
    const viewEl = document.getElementById('diary-view-content');
    if (!viewEl || !entry || !entry.id) return;
    const stale = document.getElementById('diary-deliverable-badge');
    if (stale) stale.remove();
    let items = [];
    try {
      const res = await api.get('deliverables?sourceId=' + encodeURIComponent(entry.id));
      items = (res && res.items) || [];
    } catch (e) { return; }
    if (!items.length || !document.getElementById('diary-view-content')) return;
    const badge = document.createElement('div');
    badge.id = 'diary-deliverable-badge';
    badge.style.cssText = 'margin:.5rem 0;font-size:.78rem;';
    badge.innerHTML = '\u{1F4E6} Deliverables: ' + items.map(d =>
      `${escHtml(d.name || '(untitled)')} <span style="color:var(--muted);">(${escHtml(d.statusLabel || d.status || 'draft')})</span>`
    ).join(' \u00b7 ');
    viewEl.insertBefore(badge, viewEl.firstChild);
  }

  // The mirror image of the Actions tab's source column: the commitments this
  // entry raised, read by sourceId off the RAISED_IN edge. Fetched after the
  // paint because the register is a different node type — carrying it inline
  // on every diary list row would be a join in the renderer. Every status is
  // shown, because "what did this meeting raise" is a closed question: an item
  // the meeting produced does not stop being raised by it when it is done.
  // ---------------------------------------------------------------------
  // ASR mishear corrections, scoped to the client selected on the recording.
  //
  // The same dictionary is applied automatically on every diary save for that
  // client (the inbound path a processed transcription takes), so this panel
  // has two jobs: maintain the list, and sweep what was stored before a rule
  // existed. Preview is a real dry run -- it counts and writes nothing -- which
  // is why Apply is disabled until a preview says there is something to change.
  // ---------------------------------------------------------------------
  let correctionsClientId = null;

  function lcEsc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function correctionsScope() {
    const t = (typeof liveDetail !== 'undefined' && liveDetail)
      ? liveDetail.transcription : null;
    return t ? { id: t.clientId || null, name: t.clientName || '' } : { id: null, name: '' };
  }

  // The client editing surface reaches the same panel through a client id. The
  // name is resolved here rather than interpolated into the onclick, so a client
  // name containing a quote or an apostrophe cannot break the attribute.
  function openClientCorrections(clientId) {
    const c = (clientListCache || []).find(x => x.id === clientId) || {};
    openCorrections({ id: clientId, name: c.name || '' });
  }

  function openCorrections(scope) {
    // An explicit scope is the client card; with none, the live recording's
    // client. Both open the same dictionary and the same sweep -- the scope is
    // the only thing that differs, so the client editing surface and the
    // recording toolbar cannot drift apart.
    const resolved = scope || correctionsScope();
    correctionsClientId = resolved.id;
    const overlay = document.getElementById('corrections-overlay');
    const note = document.getElementById('corrections-note');
    const list = document.getElementById('corrections-list');
    const preview = document.getElementById('corrections-preview');
    document.getElementById('corrections-client').textContent =
      resolved.name ? `for ${resolved.name}` : '';
    list.innerHTML = '';
    preview.hidden = true;
    preview.textContent = '';
    document.getElementById('corrections-apply').disabled = true;
    overlay.classList.add('open');
    if (!resolved.id) {
      // A rule is scoped to one client, so there is nothing to show and nothing
      // safe to guess. Saying which control to use is the whole remedy.
      note.textContent = 'Choose a client first — a correction belongs to one client, so there is nothing to edit until one is selected.';
      return;
    }
    note.textContent = 'Every save for this client is corrected automatically. Apply rewrites what is already stored.';
    loadCorrections();
  }

  function closeCorrections() {
    document.getElementById('corrections-overlay').classList.remove('open');
  }

  async function loadCorrections() {
    if (!correctionsClientId) return;
    try {
      const data = await api.get('live/corrections', { clientId: correctionsClientId });
      renderCorrections(data.corrections || []);
    } catch (e) {
      toastApiError(e, 'Could not load the corrections.');
    }
  }

  function renderCorrections(rules) {
    const list = document.getElementById('corrections-list');
    if (!rules.length) {
      list.innerHTML = '<div class="lc-note">No corrections yet for this client. Add one above — "Deutche Bank" in the left field, "Deutsche Bank" in the right.</div>';
      return;
    }
    list.innerHTML = rules.map(r => `
      <div class="lc-row" data-id="${lcEsc(r.id)}">
        <span class="lc-wrong">${lcEsc(r.wrong)}</span>
        <span class="lc-arrow">→</span>
        <span class="lc-right">${lcEsc(r.right)}</span>
        <span class="lc-spacer"></span>
        <button class="btn btn-sm" onclick="editCorrection('${lcEsc(r.id)}')" title="Edit">✏️</button>
        <button class="btn btn-sm" onclick="deleteCorrection('${lcEsc(r.id)}')" title="Delete">🗑</button>
      </div>`).join('');
  }

  async function addCorrection() {
    const wrong = document.getElementById('corrections-wrong').value.trim();
    const right = document.getElementById('corrections-right').value.trim();
    if (!wrong || !right) {
      toast('Both sides of a correction are required.', 3000);
      return;
    }
    try {
      await api.post('live/corrections', { clientId: correctionsClientId, wrong, right });
      document.getElementById('corrections-wrong').value = '';
      document.getElementById('corrections-right').value = '';
      await loadCorrections();
    } catch (e) {
      toastApiError(e, 'Could not add the correction.');
    }
  }

  async function editCorrection(id) {
    const row = document.querySelector(`.lc-row[data-id="${id}"]`);
    if (!row) return;
    const wrong = prompt('Heard as:', row.querySelector('.lc-wrong').textContent);
    if (wrong === null) return;
    const right = prompt('Should be:', row.querySelector('.lc-right').textContent);
    if (right === null) return;
    try {
      await api.patch('live/corrections/' + encodeURIComponent(id), { wrong, right });
      await loadCorrections();
    } catch (e) {
      toastApiError(e, 'Could not change the correction.');
    }
  }

  async function deleteCorrection(id) {
    if (!confirm('Delete this correction? Text already rewritten stays as it is.')) return;
    try {
      await api.delete('live/corrections/' + encodeURIComponent(id));
      await loadCorrections();
    } catch (e) {
      toastApiError(e, 'Could not delete the correction.');
    }
  }

  function describeCorrectionPreview(r) {
    if (!r.ruleCount) return 'No corrections are defined for this client yet.';
    const facts = r.facts || { scanned: 0, changed: 0, changes: 0, samples: [] };
    const seg = `${r.segments.changed} of ${r.segments.scanned} transcript segments`;
    const ent = `${r.entries.changed} of ${r.entries.scanned} diary entries`;
    const fct = `${facts.changed} of ${facts.scanned} facts`;
    const total = r.segments.changes + r.entries.changes + (facts.changes || 0);
    if (!total) {
      return `Nothing to change — the ${seg}, ${ent} and ${fct} already read correctly.`;
    }
    const lines = [`${total} change(s): ${seg}, ${ent}, ${fct}.`];
    (r.segments.samples || [])
      .concat(r.entries.samples || [])
      .concat(facts.samples || [])
      .slice(0, 8)
      .forEach(s => lines.push(`· ${s.wrong} → ${s.right}`));
    return lines.join('\n');
  }

  async function previewCorrections() {
    const box = document.getElementById('corrections-preview');
    const apply = document.getElementById('corrections-apply');
    box.hidden = false;
    box.textContent = 'Counting…';
    apply.disabled = true;
    try {
      const r = await api.post('live/corrections/preview', { clientId: correctionsClientId });
      const facts = r.facts || { changed: 0 };
      box.textContent = describeCorrectionPreview(r);
      apply.disabled = (r.segments.changed + r.entries.changed + (facts.changed || 0)) === 0;
    } catch (e) {
      box.textContent = 'Could not preview: ' + (e.detail || e.message || e);
    }
  }

  async function applyCorrections() {
    const box = document.getElementById('corrections-preview');
    const apply = document.getElementById('corrections-apply');
    apply.disabled = true;
    box.hidden = false;
    box.textContent = 'Applying…';
    try {
      const r = await api.post('live/corrections/apply', { clientId: correctionsClientId });
      const facts = r.facts || { changed: 0, errors: 0 };
      const failed = r.segments.errors + r.entries.errors + (facts.errors || 0);
      box.textContent =
        `Applied: ${r.segments.changed} transcript segment(s), ` +
        `${r.entries.changed} diary entr(y/ies) and ${facts.changed || 0} fact(s) rewritten.` +
        (failed ? ` ${failed} could not be rewritten — see the server log.` : '') +
        '\nRebuild a note to regenerate it from the corrected transcript.';
    } catch (e) {
      box.textContent = 'Could not apply: ' + (e.detail || e.message || e);
      apply.disabled = false;
    }
  }

  // Action-shaped headings are stripped from the rendered diary body in view
  // mode because the commitments they list are shown below as an interactive
  // checklist (driven by the action-items register). Keeping the markdown
  // section would duplicate it as a static list with unclickable boxes.
  // Titles mirror matching_utils._ACTION_SECTIONS.
  const DIARY_ACTION_SECTION_TITLES = new Set([
    'action','actions','action item','action items','action point','action points',
    'next step','next steps','follow up','follow ups','follow-up','follow-ups',
    'commitment','commitments','todo','todos','to do','to dos',
    'open question','open questions','outstanding','outstanding items','open items'
  ]);

  function stripDiaryActionSectionsForView(md) {
    const lines = String(md || '').split('\n');
    const out = [];
    let skipLevel = null;
    for (const line of lines) {
      const m = line.match(/^(#{1,6})\s+(.+?)\s*#*\s*$/);
      if (m) {
        const level = m[1].length;
        const title = m[2].replace(/\s+/g, ' ').trim().replace(/:+$/, '').toLowerCase();
        if (skipLevel !== null && level <= skipLevel) {
          skipLevel = null; // the action section ended; re-evaluate this heading
        }
        if (skipLevel === null && DIARY_ACTION_SECTION_TITLES.has(title)) {
          skipLevel = level;
          continue; // drop the action heading itself
        }
        if (skipLevel !== null) continue;
        out.push(line);
      } else {
        if (skipLevel !== null) continue;
        out.push(line);
      }
    }
    return out.join('\n').replace(/\n{3,}/g, '\n\n').replace(/\s+$/, '');
  }

  async function renderDiaryActions(entry) {
    const viewEl = document.getElementById('diary-view-content');
    if (!viewEl || !entry || !entry.id) return;
    const stale = document.getElementById('diary-actions-badge');
    if (stale) stale.remove();
    let items = [];
    try {
      const res = await api.get('action-items?sourceId=' + encodeURIComponent(entry.id));
      items = (res && res.items) || [];
    } catch (e) { return; }
    if (!items.length || !document.getElementById('diary-view-content')) return;

    const dro = !!entry.readOnly;
    const badge = document.createElement('div');
    badge.id = 'diary-actions-badge';
    badge.style.cssText = 'margin-top:1.25rem;padding-top:.75rem;border-top:1px solid var(--border);';
    const rows = items.map(a => {
      const id = String(a.id || '');
      const status = String(a.status || 'open').toLowerCase();
      const done = status === 'done';
      const dropped = status === 'dropped';
      const checked = done || dropped;
      const textStyle = (done || dropped)
        ? 'text-decoration:line-through;color:var(--muted);'
        : '';
      const meta = [];
      if (a.owner) meta.push('👤 ' + escHtml(String(a.owner)));
      if (a.dueAt) meta.push('📅 ' + escHtml(String(a.dueAt).slice(0, 10)));
      if (a.overdue) meta.push('<span style="color:#b4453f;">overdue</span>');
      if (dropped) meta.push('<span style="color:var(--muted);">(dropped)</span>');
      const metaHtml = meta.length
        ? `<div style="font-size:.75rem;color:var(--muted);margin-top:.1rem;line-height:1.3;">${meta.join(' · ')}</div>`
        : '';
      return `<label style="display:flex;align-items:flex-start;gap:.5rem;padding:.3rem 0;cursor:${dro ? 'default' : 'pointer'};">
        <input type="checkbox" ${checked ? 'checked' : ''} ${dro ? 'disabled' : ''}
               onchange="toggleDiaryAction(this,'${escHtml(id)}','${escHtml(entry.id)}')"
               style="margin-top:.15rem;flex:0 0 auto;">
        <span style="min-width:0;">
          <span style="font-size:.9rem;line-height:1.4;${textStyle}">${escHtml(a.text || '')}</span>
          ${metaHtml}
        </span>
      </label>`;
    }).join('');
    badge.innerHTML = `<div style="font-size:.75rem;font-weight:700;text-transform:uppercase;color:var(--muted);letter-spacing:.5px;margin-bottom:.35rem;">✅ Actions</div>${rows}`;
    viewEl.appendChild(badge);
  }

  async function toggleDiaryAction(cb, itemId, entryId) {
    const newStatus = cb.checked ? 'done' : 'open';
    const prev = !cb.checked;
    cb.disabled = true;
    try {
      await api.post('action-items/' + encodeURIComponent(itemId), { status: newStatus });
      toast(newStatus === 'done' ? '✅ Action marked done' : '↩️ Action reopened');
    } catch (e) {
      cb.checked = prev;
      cb.disabled = false;
      toastApiError(e, 'Could not update the action.');
      return;
    }
    cb.disabled = false;
    const entry = (typeof diaryEntries !== 'undefined' ? diaryEntries : []).find(e => e.id === entryId);
    if (entry) renderDiaryActions(entry);
  }

  function renderDiaryMetaDisplay(entry) {
    const el = document.getElementById('diary-detail-meta');
    if (!el) return;
    const meta = entry.metadata || {};
    const rows = Object.entries(meta);
    if (!rows.length) return;
    el.innerHTML = `<div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.3rem;">Metadata</div>
      <table style="width:100%; border-collapse:collapse; font-size:.8rem;">
        ${rows.map(([k, v]) => `<tr><td style="padding:2px 4px; color:var(--muted);">${escHtml(k)}</td><td style="padding:2px 4px;">${escHtml(String(v))}</td></tr>`).join('')}
      </table>`;
  }

  function renderDiaryViewMode(entry) {
    const time = entry.timestamp && entry.timestamp.includes('T') ? entry.timestamp.split('T')[1].substring(0, 5) : '';
    // A read-only grant hides every control that would 403 — see the same note
    // in renderDiaryEditMode. The server already refuses these; offering them
    // costs a click and an error toast to learn what the badge already says.
    const dro = !!entry.readOnly;
    // Visible only through a related project: the owner's own client and
    // project names are not this caller's to see.
    const hidden = !!entry.primaryScopeHidden;
    const clientLabel = hidden ? '🏢 (private)' : '🏢 ' + (entry.clientName ? escHtml(entry.clientName) + ((clientListCache.find(c=>c.id===entry.clientId)||{}).crossClient ? ' [cross]' : '') : '—');
    const projectLabel = hidden ? '📁 (private)' : '📁 ' + (entry.contextName ? escHtml(entry.contextName) : '—');
    const mentions = (entry.mentions || []).map(m =>
      `<span class="link-badge" id="dlink-badge-${entry.id}-${m.id}">
        <span class="link-content" onclick="jumpToMemory('${m.id}')" style="cursor:pointer;">👤 ${escHtml(m.name || (m.text||'').substring(0,30))}</span>
        ${dro ? '' : `<button class="link-action-btn" onclick="deleteDiaryLink('${entry.id}', '${m.id}')" name="Delete">🗑️</button>`}
      </span>`
    ).join('');
    // Scope chips are editors on a read-only grant: they read as the current
    // value and stay inert, rather than disappearing and leaving the record
    // looking unscoped.
    const clientChip = dro
      ? `<span class="scope-chip scope-chip--client">${clientLabel}</span>`
      : `<button class="scope-chip scope-chip--client" onclick="_diaryPickClient(this,'${entry.id}')" title="Click to change client">${clientLabel}</button>`;
    const projectChip = dro
      ? `<span class="scope-chip scope-chip--project">${projectLabel}</span>`
      : `<button class="scope-chip scope-chip--project" onclick="_diaryPickProject(this,'${entry.id}')" title="Click to change project">${projectLabel}</button>`;

    return `
      <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:1.5rem; border-bottom: 2px solid var(--primary-light); padding-bottom: 0.75rem;">
        <div>
          <div style="font-size:.75rem; font-weight:600; color:var(--muted); text-transform:uppercase; letter-spacing:.03em; margin-bottom:.25rem;">
            📅 ${entry.date}${time ? ' · ' + time : ''}
          </div>
          <h2 style="margin:0; font-size:1.15rem;">${escHtml(diaryEntryTitle(entry))}</h2>
        </div>
        <div style="display:flex; gap:0.5rem; align-items:center; flex-shrink:0; margin-left:1rem;">
          ${dro ? '<span style="font-size:.8rem;color:var(--muted);white-space:nowrap;">🔒 read-only</span>' : ''}
          <button class="item-menu-btn" onclick="_showDiaryMenu(this, '${entry.id}')">☰</button>
        </div>
      </div>
      <div class="fact-detail-scope diary-scope-row" id="diary-scope-row-${entry.id}" style="margin-bottom:.75rem; display:flex; flex-wrap:wrap; gap:.4rem; align-items:center;">
        ${clientChip}
        ${projectChip}
        <span style="font-size:.75rem;color:var(--muted);margin-left:.25rem;">🔗</span>
        ${(entry.relevantClients||[]).filter(rc=>rc.id!==entry.clientId && rc.id!==entry.contextId).map(rc=>`<span class="scope-chip scope-chip--relevant">${rc.kind === 'context' ? '📁 ' : ''}${escHtml(rc.name)}${dro ? '' : `<button class="scope-chip-remove" onclick="_diaryRemoveRelevant('${entry.id}','${rc.id}')" title="Remove">×</button>`}</span>`).join('')}
        ${dro ? '' : `<button class="scope-chip scope-chip--add" onclick="_diaryAddRelevant(this,'${entry.id}')" title="Add relevant client">＋</button>`}
      </div>
      <div class="markdown-body">${marked.parse(stripDiaryActionSectionsForView(entry.content || ''))}</div>
      <div id="diary-detail-meta" style="margin-top:1rem;"></div>
      <div style="margin-top:1.5rem; padding-top:1rem; border-top:1px solid var(--border);">
        <div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.4rem;">Linked Facts ${mentions ? '(' + (entry.mentions||[]).length + ')' : ''}</div>
        ${mentions || '<span style="font-size:.85rem;color:var(--muted);">No linked facts.</span>'}
        ${dro ? '' : `<div style="margin-top:.5rem; display:flex; gap:.5rem; flex-wrap:wrap;">
          <button class="btn btn-ghost btn-sm" onclick="toggleDiaryLinkForm('${entry.id}')">🔗 Link to fact</button>
        </div>
        <div id="dlink-form-${entry.id}" style="display:none; margin-top:.5rem; padding:.5rem; background:var(--bg); border-radius:6px; border:1px solid var(--border);">
          <input type="search" id="dlink-q-${entry.id}" placeholder="Search memories and diary entries…" autocomplete="off"
                 style="width:100%; padding:.3rem .5rem; border:1px solid var(--border); border-radius:4px; font-size:.8rem; margin-bottom:.3rem;"
                 oninput="dlinkSearch('${entry.id}')" onkeydown="dlinkKeys('${entry.id}', event)">
          <div id="dlink-results-${entry.id}" class="pane-link-results"></div>
          <div id="dlink-chosen-${entry.id}" class="pane-link-chosen" style="display:none; margin-bottom:.3rem;">
            <span id="dlink-chosen-name-${entry.id}" style="flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:.8rem;"></span>
            <button class="btn btn-ghost btn-sm" onclick="dlinkClear('${entry.id}')">Change</button>
          </div>
          <div style="display:flex; gap:.3rem;">
            <button class="btn btn-primary btn-sm" onclick="saveDiaryLink('${entry.id}')">Link</button>
            <button class="btn btn-ghost btn-sm" onclick="toggleDiaryLinkForm('${entry.id}')">Cancel</button>
          </div>
        </div>`}
      </div>`;
  }

  // ── Diary scope popup helpers ──────────────────────────────────────────────

  // Single-select popup: items = [{label, value, muted}]; onSelect(value) on pick.
  // Anchors below anchorEl; closes on outside click via _hideItemMenu.
  function _showScopePopup(anchorEl, items, onSelect) {
    _hideItemMenu();
    const rect = anchorEl.getBoundingClientRect();
    const menu = document.createElement('div');
    menu.className = 'context-menu';
    menu.style.minWidth = Math.max(rect.width, 180) + 'px';
    menu.style.maxHeight = '280px';
    menu.style.overflowY = 'auto';
    let html = '';
    for (const it of items) {
      const mutedStyle = it.muted ? 'opacity:.6;font-style:italic;' : '';
      html += `<div class="context-menu-item" style="${mutedStyle}" data-val="${escHtml(String(it.value ?? ''))}">${escHtml(it.label)}</div>`;
    }
    menu.innerHTML = html;
    document.body.appendChild(menu);
    _positionPopup(menu, rect);
    menu.addEventListener('click', e => {
      const el = e.target.closest('.context-menu-item');
      if (!el) return;
      _hideItemMenu();
      onSelect(el.dataset.val);
    });
    _itemMenu = menu;
    setTimeout(() => document.addEventListener('click', _hideItemMenu, { capture: true }), 0);
  }

  // Multi-select popup with checkboxes + Confirm button.
  // items = [{label, value, checked}]; onConfirm(selectedValues[]) called on confirm.
  function _positionPopup(menu, rect) {
    const mh = menu.offsetHeight || 240;
    const mw = menu.offsetWidth  || 200;
    let top = rect.bottom + 4, left = rect.left;
    if (top + mh > window.innerHeight - 8) top = rect.top - mh - 4;
    if (left + mw > window.innerWidth  - 8) left = window.innerWidth - mw - 8;
    if (left < 4) left = 4;
    menu.style.top  = top  + 'px';
    menu.style.left = left + 'px';
  }

  // Strip any relevantClients that duplicate clientId, firing DELETE requests as needed.
  async function _stripDuplicateRelevant(entry, clientId) {
    if (!clientId || !entry.relevantClients) return;
    const dupe = entry.relevantClients.find(rc => rc.id === clientId);
    if (!dupe) return;
    await api.delete('diary/' + entry.id + '/relevant/' + clientId);
    entry.relevantClients = entry.relevantClients.filter(rc => rc.id !== clientId);
  }

  async function _diaryPickClient(anchorEl, entryId) {
    await ensureClients();
    const entry = diaryEntries.find(e => e.id === entryId);
    if (!entry) return;
    const items = [
      { label: '— No client —', value: '', muted: true },
      ...clientListCache.map(c => ({ label: (c.effectiveActive !== false ? '🟢 ' : '⚪ ') + c.name + (c.crossClient ? ' [cross]' : ''), value: c.id }))
    ];
    _showScopePopup(anchorEl, items, async val => {
      try {
        // Always null the project when client changes
        const scope = await api.put('diary/' + entryId + '/scope', { clientId: val || null, contextId: null });
        Object.assign(entry, { clientId: scope.clientId, clientName: scope.clientName, contextId: scope.contextId, contextName: scope.contextName });
        // Remove new client from relevantClients if it was there
        await _stripDuplicateRelevant(entry, scope.clientId);
        renderDiaryEntryView(entry);
        renderDiarySidebar();
      } catch(e) { toast('❌ Could not update client'); }
    });
  }

  async function _factPickClient(anchorEl, factId) {
    await ensureClients();
    const fact = memories.find(m => m.id === factId);
    if (!fact) return;
    const items = [
      { label: '— No client —', value: '', muted: true },
      ...clientListCache.map(c => ({ label: (c.effectiveActive !== false ? '🟢 ' : '⚪ ') + c.name + (c.crossClient ? ' [cross]' : ''), value: c.id }))
    ];
    _showScopePopup(anchorEl, items, async val => {
      try {
        const scope = await api.put('memories/' + factId + '/scope', { clientId: val || null, contextId: null });
        Object.assign(fact, scope);
        renderMemories();
        renderFactPane(fact);
      } catch(e) { toast('❌ Could not update client'); }
    });
  }
  async function _factPickProject(anchorEl, factId) {
    await ensureClients();
    const fact = memories.find(m => m.id === factId);
    if (!fact) return;
    if (!fact.clientId) { toast('Set a client first'); return; }
    const client = clientListCache.find(c => c.id === fact.clientId);
    const items = [
      { label: '— No project —', value: '', muted: true },
      ...((client && client.contexts) || []).map(x => ({ label: x.name, value: x.id }))
    ];
    _showScopePopup(anchorEl, items, async val => {
      try {
        const scope = await api.put('memories/' + factId + '/scope', { clientId: fact.clientId, contextId: val || null });
        Object.assign(fact, scope);
        renderFactPane(fact);
      } catch(e) { toast('❌ Could not update project'); }
    });
  }

  // Related entries can be a client or a project. Both are RELEVANT_TO targets,
  // so the picker used to show only clients because that was all it enumerated
  // -- a fact could never be marked related to a project.
  function _relatedCandidates(record) {
    const existing = new Set((record.relevantClients || []).map(rc => rc.id));
    const taken = new Set([record.clientId, record.contextId].filter(Boolean));
    const items = [];
    for (const c of clientListCache) {
      if (taken.has(c.id) || existing.has(c.id)) continue;
      items.push({
        label: (c.effectiveActive !== false ? '🟢 ' : '⚪ ') + c.name + (c.crossClient ? ' [cross]' : ''),
        value: c.id, kind: 'client'
      });
      for (const ctx of (c.contexts || [])) {
        if (!ctx.id || taken.has(ctx.id) || existing.has(ctx.id)) continue;
        items.push({ label: '   📁 ' + ctx.name, value: ctx.id, kind: 'context' });
      }
    }
    return items;
  }

  async function _factAddRelevant(anchorEl, factId) {
    await ensureClients();
    const fact = memories.find(m => m.id === factId);
    if (!fact) return;
    const items = _relatedCandidates(fact);
    if (!items.length) { toast('No other clients or projects to add'); return; }
    _showScopePopup(anchorEl, items, async val => {
      try {
        await api.post('memories/' + factId + '/relevant', { clientId: val });
        const picked = items.find(i => i.value === val);
        if (picked) {
          if (!fact.relevantClients) fact.relevantClients = [];
          fact.relevantClients.push({ id: picked.value, name: picked.label.replace(/^\s*(🟢|⚪)\s*/, '').replace(/^📁\s*/, ''), kind: picked.kind });
        }
        renderMemories();
        renderFactPane(fact);
      } catch(e) { toast('❌ Could not add related entry'); }
    });
  }

  async function _factRemoveRelevant(factId, clientId) {
    const fact = memories.find(m => m.id === factId);
    if (!fact) return;
    try {
      await api.delete('memories/' + factId + '/relevant/' + clientId);
      if (fact.relevantClients) fact.relevantClients = fact.relevantClients.filter(rc => rc.id !== clientId);
      renderMemories();
      renderFactPane(fact);
    } catch(e) { toast('❌ Could not remove related entry'); }
  }

  async function _diaryPickProject(anchorEl, entryId) {
    await ensureClients();
    const entry = diaryEntries.find(e => e.id === entryId);
    if (!entry) return;
    if (!entry.clientId) { toast('Set a client first'); return; }
    const client = clientListCache.find(c => c.id === entry.clientId);
    const ctxs = (client && client.contexts) || [];
    const items = [
      { label: '— No project —', value: '', muted: true },
      ...ctxs.map(x => ({ label: x.name, value: x.id }))
    ];
    _showScopePopup(anchorEl, items, async val => {
      try {
        const scope = await api.put('diary/' + entryId + '/scope', { clientId: entry.clientId, contextId: val || null });
        Object.assign(entry, { clientId: scope.clientId, clientName: scope.clientName, contextId: scope.contextId, contextName: scope.contextName });
        // Remove primary client from relevantClients if present (safety)
        await _stripDuplicateRelevant(entry, scope.clientId);
        renderDiaryEntryView(entry);
      } catch(e) { toast('❌ Could not update project'); }
    });
  }

  async function _diaryAddRelevant(anchorEl, entryId) {
    await ensureClients();
    const entry = diaryEntries.find(e => e.id === entryId);
    if (!entry) return;
    const items = _relatedCandidates(entry);
    if (!items.length) { toast('No other clients or projects to add'); return; }
    _showScopePopup(anchorEl, items, async val => {
      try {
        await api.post('diary/' + entryId + '/relevant', { clientId: val });
        const picked = items.find(i => i.value === val);
        if (picked) {
          if (!entry.relevantClients) entry.relevantClients = [];
          entry.relevantClients.push({ id: picked.value, name: picked.label.replace(/^\s*(🟢|⚪)\s*/, '').replace(/^📁\s*/, ''), kind: picked.kind });
        }
        renderDiaryEntryView(entry);
      } catch(e) { toast('❌ Could not add relevant entry'); }
    });
  }

  async function _diaryRemoveRelevant(entryId, clientId) {
    const entry = diaryEntries.find(e => e.id === entryId);
    if (!entry) return;
    try {
      await api.delete('diary/' + entryId + '/relevant/' + clientId);
      if (entry.relevantClients) entry.relevantClients = entry.relevantClients.filter(rc => rc.id !== clientId);
      renderDiaryEntryView(entry);
    } catch(e) { toast('❌ Could not remove relevant client'); }
  }

  // ── End diary scope popup helpers ──────────────────────────────────────────

  async function renderDiaryEditMode(entryId) {
    await ensureClients();
    const entry = diaryEntries.find(e => e.id === entryId);
    if (!entry) return;
    activeDiaryId = entryId;
    const viewEl = document.getElementById('diary-view-content');
    viewEl.classList.remove('empty');

    // A read-only grant hides every control that would 403. The server already
    // refuses these; offering them costs a click and an error toast to learn
    // what the badge in the footer already says.
    const dro = !!entry.readOnly;
    const roAttr = dro ? ' disabled' : '';

    const mentions = (entry.mentions || []).map(m =>
      `<span class="link-badge" id="dlink-badge-${entry.id}-${m.id}">
        <span class="link-content" onclick="jumpToMemory('${m.id}')" style="cursor:pointer;">👤 ${escHtml(m.name || (m.text||'').substring(0,30))}</span>
        ${dro ? '' : `<button class="link-action-btn" onclick="deleteDiaryLink('${entry.id}', '${m.id}', true)" name="Delete">🗑️</button>`}
      </span>`
    ).join('');

    const dlinkBlock = dro ? '' :
      '<div id="dlink-form-' + entry.id + '" style="display:none; margin-top:.5rem; padding:.5rem; background:var(--bg); border-radius:6px; border:1px solid var(--border);">' +
        '<input type="search" id="dlink-q-' + entry.id + '" placeholder="Search memories and facts…" autocomplete="off" ' +
               'style="width:100%; padding:.3rem .5rem; border:1px solid var(--border); border-radius:4px; font-size:.8rem; margin-bottom:.3rem;" ' +
               'oninput="dlinkSearch(\'' + entry.id + '\')" onkeydown="dlinkKeys(\'' + entry.id + '\', event)">' +
        '<div id="dlink-results-' + entry.id + '" class="pane-link-results"></div>' +
        '<div id="dlink-chosen-' + entry.id + '" class="pane-link-chosen" style="display:none; margin-bottom:.3rem;">' +
          '<span id="dlink-chosen-name-' + entry.id + '" style="flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:.8rem;"></span>' +
          '<button class="btn btn-ghost btn-sm" onclick="dlinkClear(\'' + entry.id + '\')">Change</button>' +
        '</div>' +
        '<div style="display:flex; gap:.3rem;">' +
          '<button class="btn btn-primary btn-sm" onclick="saveDiaryLink(\'' + entry.id + '\')">Link</button>' +
          '<button class="btn btn-ghost btn-sm" onclick="toggleDiaryLinkForm(\'' + entry.id + '\')">Cancel</button>' +
        '</div>' +
      '</div>';

    viewEl.innerHTML = `
      <div style="border-bottom: 2px solid var(--primary-light); padding-bottom: .75rem; margin-bottom:1rem;">
        <div style="font-size:.75rem;font-weight:700;text-transform:uppercase;color:var(--muted);letter-spacing:.5px;margin-bottom:.5rem;">✏️ Editing Entry</div>
        <div style="margin-bottom:.5rem;">
          <label style="font-size:.75rem;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;display:block;margin-bottom:.2rem;">Title</label>
          <input id="de-name" value="${escHtml(entry.name || '')}"${roAttr} style="width:100%;padding:.4rem .5rem;border:1px solid var(--border);border-radius:6px;font-size:.85rem;">
        </div>
        <div style="margin-bottom:.5rem;">
          <label style="font-size:.75rem;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;display:block;margin-bottom:.2rem;">Date & Time</label>
          <input type="datetime-local" id="de-timestamp" value="${entry.timestamp || ''}"${roAttr} style="width:100%;padding:.4rem .5rem;border:1px solid var(--border);border-radius:6px;font-size:.85rem;">
        </div>
        <div style="margin-bottom:.5rem;">
          <label style="font-size:.75rem;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;display:block;margin-bottom:.2rem;">Content</label>
          ${mdBarHtml('de-content')}
          <textarea id="de-content"${roAttr} style="width:100%;min-height:200px;padding:.4rem .5rem;border:1px solid var(--border);border-radius:6px;font-size:.85rem;font-family:inherit;">${escHtml(entry.content || '')}</textarea>
          ${mdPreviewHtml('de-content')}
        </div>
        <div style="margin-bottom:.5rem;display:flex;gap:.75rem;flex-wrap:wrap;">
          <div style="flex:1;min-width:120px;">
            <label for="de-client" style="font-size:.75rem;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;display:block;margin-bottom:.2rem;">Client</label>
            <select id="de-client"${roAttr} onchange="onDeClientChange()" style="width:100%;padding:.35rem .5rem;border:1px solid var(--border);border-radius:6px;font-size:.85rem;">
              <option value="">— No client —</option>
              ${(clientListCache||[]).map(c=>`<option value="${c.id}"${c.id===(entry.clientId||'')?'  selected':''}>${escHtml(c.name)}${c.crossClient?' [cross]':''}</option>`).join('')}
            </select>
          </div>
          <div style="flex:1;min-width:120px;">
            <label for="de-project" style="font-size:.75rem;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;display:block;margin-bottom:.2rem;">Project</label>
            <select id="de-project"${roAttr} style="width:100%;padding:.35rem .5rem;border:1px solid var(--border);border-radius:6px;font-size:.85rem;"></select>
          </div>
        </div>
        <div id="de-meta-section"></div>
      </div>
      <div style="margin-top:.5rem; padding-top:.5rem; border-top:1px solid var(--border);">
        <div style="font-size:.75rem;font-weight:700;text-transform:uppercase;color:var(--muted);letter-spacing:.5px;margin-bottom:.4rem;">Linked Facts</div>
        ${mentions || '<span style="font-size:.85rem;color:var(--muted);">No linked facts.</span>'}
        <div style="margin-top:.5rem; display:flex; gap:.5rem; flex-wrap:wrap;">
          ${dro ? '' : `<button class="btn btn-ghost btn-sm" onclick="toggleDiaryLinkForm('${entry.id}')">🔗 Link to fact</button>`}
        </div>
        ${dlinkBlock}
      </div>
      <div style="display:flex; gap:.5rem; justify-content:flex-end; margin-top:1rem; padding-top:.75rem; border-top:1px solid var(--border);">
        ${entry.ownerUserId ? `<span style="font-size:.8rem;color:var(--muted);align-self:center;">🔗 shared by ${escHtml(entry.ownerUserId)}</span>` : ''}
        ${dro ? `<span style="font-size:.8rem;color:var(--muted);align-self:center;">🔒 read-only</span>` : ''}
        <button class="btn btn-ghost" onclick="selectDiaryEntry('${entry.id}')">Cancel</button>
        ${dro ? '' : `<button class="btn btn-primary" onclick="saveDiaryEdit('${entry.id}', this)">💾 Save</button>`}
      </div>`;
    renderDiaryMetaEditor(entry);
    fillDeProjects(entry.clientId, entry.contextId);
    mdEditorWire('de-content');
  }

  function renderDiaryMetaEditor(entry) {
    const el = document.getElementById('de-meta-section');
    if (!el) return;
    const meta = entry.metadata || {};
    const rows = Object.entries(meta);
    el.innerHTML = `<div style="font-size:.75rem; font-weight:700; text-transform:uppercase; color:var(--muted); letter-spacing:.5px; margin-bottom:.3rem;">Metadata</div>
      <table id="de-meta-editor-table" style="width:100%; border-collapse:collapse; font-size:.8rem; margin-bottom:.3rem;">
        <thead><tr><th style="text-align:left; padding:2px 4px; color:var(--muted);">Key</th><th style="text-align:left; padding:2px 4px; color:var(--muted);">Value</th><th></th></tr></thead>
        <tbody>
          ${rows.map(([k, v]) => `<tr data-key="${escHtml(k)}">
            <td style="padding:2px 4px;"><input class="de-meta-key" value="${escHtml(k)}" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="de-meta-val" value="${escHtml(String(v))}" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" name="Delete">🗑️</button></td>
          </tr>`).join('')}
          <tr data-key="">
            <td style="padding:2px 4px;"><input class="de-meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="de-meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" name="Delete">🗑️</button></td>
          </tr>
        </tbody>
      </table>
      <button class="btn btn-ghost btn-sm" onclick="addDiaryMetaRow()">➕ Add Row</button>`;
  }

  function removeDiaryMetaRow(btn) {
    const row = btn.closest('tr');
    const key = row.querySelector('.de-meta-key')?.value?.trim();
    const tbody = row.closest('tbody');
    if (key && key !== row.dataset.key) return;
    if (tbody.querySelectorAll('tr').length > 1) {
      row.remove();
    } else {
      row.querySelectorAll('input').forEach(i => i.value = '');
    }
  }

  function addDiaryMetaRow() {
    const table = document.getElementById('de-meta-editor-table');
    if (!table) return;
    const tbody = table.querySelector('tbody');
    const tr = document.createElement('tr');
    tr.innerHTML = `<td style="padding:2px 4px;"><input class="de-meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
      <td style="padding:2px 4px;"><input class="de-meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
      <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" name="Delete">🗑️</button></td>`;    tbody.appendChild(tr);
    tr.querySelector('.de-meta-key').focus();
  }

  function getDiaryMetaFromEditor() {
    const table = document.getElementById('de-meta-editor-table');
    if (!table) return {};
    const meta = {};
    table.querySelectorAll('tbody tr').forEach(tr => {
      const k = tr.querySelector('.de-meta-key')?.value?.trim();
      const v = tr.querySelector('.de-meta-val')?.value?.trim();
      if (k) meta[k] = v;
    });
    return meta;
  }

  // A diary save is not a quick request: it embeds the text, then extracts
  // keywords and people names, which is one LLM call per window of the entry.
  // On a long transcription that is tens of seconds with no feedback, and a
  // second tap fires a second save. So the button is disabled and relabelled
  // for the duration, and restored in `finally` — including when the save
  // throws, which is the case that used to leave it stuck.
  async function _busy(btn, label, work) {
    if (!btn) { await work(); return; }
    const original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '⏳ ' + label;
    try {
      await work();
    } finally {
      btn.disabled = false;
      btn.innerHTML = original;
    }
  }

  async function saveDiaryEdit(entryId, btn) {
    const name = document.getElementById('de-name').value.trim();
    await ensureClients();
    const timestamp = document.getElementById('de-timestamp').value;
    const content = document.getElementById('de-content').value.trim();
    if (!name || !timestamp || !content) { toast('⚠️ Title, Date, and Content are required'); return; }
    const metadata = getDiaryMetaFromEditor();
    // PUT /api/diary/{id} takes the same DiaryCreate body as POST /api/diary.
    // This used to reference an undeclared `payload` (and a stray api.post copied
    // in from the memory editor), so the ReferenceError was thrown BEFORE the try
    // below: no request, no toast, and only a console error.
    const payload = {id: entryId, name, timestamp, content, metadata};
    return _busy(btn, 'Saving…', async () => {
      try {
      const updated = await api.put('diary/' + entryId, payload);
      const entry = diaryEntries.find(e => e.id === entryId);
      if (entry) { entry.name = updated.name; entry.content = updated.content; entry.timestamp = updated.timestamp; entry.date = updated.timestamp.substring(0,10); entry.metadata = updated.metadata; }
      const deClient = document.getElementById('de-client');
      const deProject = document.getElementById('de-project');
      if (deClient && deProject) {
        const scope = await api.put('diary/' + entryId + '/scope', {
          clientId: deClient.value || null,
          contextId: deProject.value || null
        });
        if (entry) { entry.clientId = scope.clientId; entry.clientName = scope.clientName; entry.contextId = scope.contextId; entry.contextName = scope.contextName; }
      }
      toast('✅ Diary entry updated');
      selectDiaryEntry(entryId);
    } catch(e) { toast('❌ Error updating entry'); }
    });
  }

  function toggleDiaryLinkForm(entryId) {
    const el = document.getElementById('dlink-form-' + entryId);
    if (!el) return;
    const closing = el.style.display !== 'none';
    el.style.display = closing ? 'none' : 'block';
    // Re-seed on open: the same form is reused across entries and across
    // opens, and a stale picked target from the last entry would link the
    // wrong fact.
    if (!closing) dlinkReset(entryId);
  }

  // -------------------------------------------------------------------------
  // Diary "Link to fact" target picker.
  //
  // This was <input list="fact-datalist-dropdown">, whose options carried the
  // raw UUID as the value and the name as the label -- so it rendered as a
  // 1000-row popup of names, submitted a UUID that was never displayed, and
  // its only failure mode was a toast reading "Enter a fact ID". A datalist is
  // a dropdown with a search box bolted on; on a vault this size that is worse
  // than no control at all.
  //
  // It is deliberately the same picker as the fact pane's (paneLink* above),
  // and for the same reasons: candidates are filtered client-side as you type,
  // the expression matches renderMemories() so both lists agree on what a query
  // means, and an already-mentioned fact is not offered -- a second MENTIONS
  // edge to the same fact is a duplicate, not a new link.
  // -------------------------------------------------------------------------
  const _DLINK_LIMIT = 12;
  let _dLink = {};

  function _dlinkState(entryId) {
    if (!_dLink[entryId]) _dLink[entryId] = { q: '', targetId: null, results: [], active: 0 };
    return _dLink[entryId];
  }

  // Linking a diary entry to a fact must offer facts, and the fact pane's
  // picker must offer diary entries — the two directions are one feature, and
  // a picker that only knows about one side is a picker that cannot complete
  // the link it exists to create. So this mirrors paneLinkCandidates exactly
  // and reuses its helpers, rather than keeping a second, narrower
  // implementation of "what can be linked".
  function dlinkCandidates(entryId, q) {
    const needle = (q || '').trim().toLowerCase();
    const entry = diaryEntries.find(e => e.id === entryId);
    const linked = new Set((entry && entry.mentions || []).map(m => m.id));
    const out = [];
    for (const m of memories) {
      if (linked.has(m.id)) continue;
      const name = (m.name || '').toLowerCase();
      if (needle && !m.text.toLowerCase().includes(needle) && !name.includes(needle)
          && !String(m.category || '').toLowerCase().includes(needle)) continue;
      out.push({ kind: 'fact', rec: m });
      if (out.length >= 200) break;
    }
    for (const e of diaryEntries) {
      if (linked.has(e.id) || e.id === entryId) continue;
      if (needle && !_paneLinkDiaryHaystack(e).includes(needle)) continue;
      out.push({ kind: 'diary', rec: e });
      if (out.length >= 400) break;
    }
    out.sort((a, b) => _paneLinkSortKey(a).localeCompare(_paneLinkSortKey(b)));
    return out.slice(0, _DLINK_LIMIT);
  }

  function dlinkSearch(entryId) {
    const st = _dlinkState(entryId);
    const input = document.getElementById('dlink-q-' + entryId);
    st.q = input ? input.value : '';
    st.results = dlinkCandidates(entryId, st.q);
    st.active = 0;
    dlinkRender(entryId);
  }

  function dlinkRender(entryId) {
    const st = _dlinkState(entryId);
    const box = document.getElementById('dlink-results-' + entryId);
    const chosen = document.getElementById('dlink-chosen-' + entryId);
    const chosenName = document.getElementById('dlink-chosen-name-' + entryId);
    if (chosen) {
      chosen.style.display = st.targetId ? 'flex' : 'none';
      if (st.targetId && chosenName) {
        const t = memories.find(x => x.id === st.targetId)
          || diaryEntries.find(x => x.id === st.targetId);
        chosenName.textContent = t ? (t.name || (t.text || t.content || '').substring(0, 60)) : st.targetId;
      }
    }
    if (!box) return;
    if (st.targetId) { box.innerHTML = ''; return; }
    if (!st.results.length) {
      box.innerHTML = st.q.trim()
        ? '<p class="empty" style="padding:.5rem .6rem; font-size:.8rem;">No matching memories or diary entries.</p>'
        : '';
      return;
    }
    box.innerHTML = st.results.map((c, i) => {
      const title = _paneLinkTitle(c) || c.rec.id;
      const body = _paneLinkBody(c).replace(/\s+/g, ' ').trim();
      const kindLine = c.kind === 'diary'
        ? `📓 Diary${c.rec.date ? ' · ' + c.rec.date : (c.rec.timestamp ? ' · ' + String(c.rec.timestamp).slice(0, 10) : '')}`
        : `🗂️ Memory${c.rec.category ? ' · ' + c.rec.category : ''}`;
      return `<div class="pane-link-result${i === st.active ? ' active' : ''}" onclick="dlinkPick('${entryId}', '${c.rec.id}')">
        <div>${escHtml(title)}</div>
        ${body ? `<div class="result-snippet">${escHtml(kindLine)} — ${escHtml(body.substring(0, 70))}…</div>` : `<div class="result-snippet">${escHtml(kindLine)}</div>`}
      </div>`;
    }).join('');
  }

  function dlinkPick(entryId, targetId) {
    const st = _dlinkState(entryId);
    st.targetId = targetId;
    st.q = '';
    st.results = [];
    const input = document.getElementById('dlink-q-' + entryId);
    if (input) input.value = '';
    dlinkRender(entryId);
  }

  function dlinkClear(entryId) {
    const st = _dlinkState(entryId);
    st.targetId = null;
    const input = document.getElementById('dlink-q-' + entryId);
    if (input) { input.value = ''; input.focus(); }
    dlinkSearch(entryId);
  }

  function dlinkKeys(entryId, ev) {
    const st = _dlinkState(entryId);
    if (st.targetId) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (!st.results.length) return;
      const n = st.results.length;
      st.active = (st.active + (ev.key === 'ArrowDown' ? 1 : n - 1)) % n;
      dlinkRender(entryId);
    } else if (ev.key === 'Enter') {
      const pick = st.results[st.active];
      if (pick) { ev.preventDefault(); dlinkPick(entryId, pick.rec.id); }
    } else if (ev.key === 'Escape') {
      const input = document.getElementById('dlink-q-' + entryId);
      if (input && input.value) { input.value = ''; dlinkSearch(entryId); }
    }
  }

  function dlinkReset(entryId) {
    _dLink[entryId] = { q: '', targetId: null, results: [], active: 0 };
    const input = document.getElementById('dlink-q-' + entryId);
    if (input) input.value = '';
    dlinkRender(entryId);
  }

  async function saveDiaryLink(entryId) {
    const targetVal = _dlinkState(entryId).targetId;
    if (!targetVal) { toast('⚠️ Pick a memory to link'); return; }
    try {
      await api.post('diary/' + entryId + '/link', {factId: targetVal});
      toast('🔗 Linked');
      const entry = diaryEntries.find(e => e.id === entryId);
      if (entry && !entry.mentions) entry.mentions = [];
      const updated = await api.get('diary/' + entryId);
      if (entry) { Object.assign(entry, updated); }
      // Re-render in the current mode
      const inEdit = document.getElementById('de-name');
      if (inEdit) renderDiaryEditMode(entryId);
      else renderDiaryEntryView(entry);
    } catch(e) { toast('❌ Error linking'); }
  }

  async function deleteDiaryLink(entryId, factId, keepEdit) {
    if (!confirm('Remove this link?')) return;
    try {
      await api.delete('diary/' + entryId + '/link/' + factId);
      toast('🗑️ Link removed');
      const entry = diaryEntries.find(e => e.id === entryId);
      if (entry && entry.mentions) { entry.mentions = entry.mentions.filter(m => m.id !== factId); }
      if (keepEdit) renderDiaryEditMode(entryId);
      else renderDiaryEntryView(entry);
    } catch(e) { toast('❌ Error removing link'); }
  }

  function editEntry(id) {
    renderDiaryEditMode(id);
  }

  function editLastEntry(date) {
    const dayEntries = diaryEntries.filter(d => d.date === date).sort((a, b) => (b.timestamp || "").localeCompare(a.timestamp || ""));
    if (!dayEntries.length) return;
    editEntry(dayEntries[0].id);
  }

  function showDiaryEditor() {
    activeDiaryId = null;
    selectedDiaryDate = null;
    renderDiaryMonthPager();
    renderDiarySidebar();
    document.getElementById('diary-viewer').style.display = 'none';
    const ed = document.getElementById('diary-editor');
    ed.style.display = 'block';
    document.getElementById('diary-id').value = '';
    document.getElementById('diary-name').value = '';
    document.getElementById('diary-timestamp').value = new Date().toISOString().slice(0, 16);
    document.getElementById('diary-content').value = '';
    saveSessionState();
  }
  function cancelDiaryEdit() { if (activeDiaryId) selectDiaryEntry(activeDiaryId); else if (diaryEntries.length) selectDiaryEntry(diaryEntries[0].id); else document.getElementById('diary-editor').style.display = 'none'; }

  async function deleteDiaryEntry(id) {
    if (!confirm('Delete this diary entry? This cannot be undone.')) return;
    try {
      await api.delete('diary/' + id);
      diaryEntries = diaryEntries.filter(e => e.id !== id);
      renderDiaryMonthPager();
      renderDiarySidebar();
      if (activeDiaryId === id) { activeDiaryId = null; document.getElementById('diary-viewer').style.display = 'block'; document.getElementById('diary-view-content').innerHTML = '<p class="empty">Entry deleted.</p>'; }
      else if (diaryEntries.length && !activeDiaryId) selectDiaryEntry(diaryEntries[0].id);
      saveSessionState();
      toast('🗑️ Entry deleted');
    } catch(e) { toast('❌ Error deleting entry'); }
  }
  function editCurrentEntry() {
    if (!activeDiaryId) return;
    editEntry(activeDiaryId);
  }

  async function saveDiary(btn) {
    const id = document.getElementById('diary-id').value;
    const name = document.getElementById('diary-name').value.trim();
    const timestamp = document.getElementById('diary-timestamp').value;
    const content = document.getElementById('diary-content').value.trim();

    if (!name || !timestamp || !content) {
      toast('⚠️ Title, Date, and Content are required');
      return;
    }

    return _busy(btn, 'Saving…', async () => {
      try {
        await api.post('diary', {id, name, timestamp, content});
        toast('📖 Saved');
        await loadDiary();
      } catch(e) { toast('❌ Error saving entry'); }
    });
  }

  let duplicateClusters = [];

  function renderDuplicateEmptyState(message = 'Run a scan to find possible duplicate memories.') {
    const el = document.getElementById('dedup-clusters');
    if (el) el.innerHTML = `<div class="card"><p class="empty" style="padding:1rem 0;">${escHtml(message)}</p></div>`;
  }

  async function scanDuplicates() {
    const category = document.getElementById('dedup-category').value.trim() || 'People';
    const threshold = Number(document.getElementById('dedup-threshold').value);
    const maxCluster = Number(document.getElementById('dedup-max-cluster').value);
    const btn = document.getElementById('dedup-scan-btn');
    const status = document.getElementById('dedup-status');
    if (!Number.isFinite(threshold) || threshold < 0 || threshold > 1 || !Number.isInteger(maxCluster) || maxCluster < 2 || maxCluster > MERGE_MAX_CLUSTER) {
      toast(`⚠️ Check the threshold and cluster size (max ${MERGE_MAX_CLUSTER})`);
      return;
    }
    btn.disabled = true;
    status.textContent = 'Scanning duplicate candidates…';
    try {
      duplicateClusters = await api.get(`duplicates?category=${encodeURIComponent(category)}&threshold=${threshold}&max_cluster=${maxCluster}`);
      status.textContent = duplicateClusters.length
        ? `${duplicateClusters.length} cluster${duplicateClusters.length === 1 ? '' : 's'} found. Review each one before merging.`
        : 'No duplicate clusters found for this category and threshold.';
      renderDuplicateClusters();
    } catch(e) {
      status.textContent = 'Could not scan duplicate candidates.';
      renderDuplicateEmptyState('⚠️ Duplicate scan failed.');
    } finally {
      btn.disabled = false;
    }
  }

  function duplicateRecord(id, member = {}) {
    const memory = memories.find(m => m.id === id);
    if (memory) return memory;
    return {
      id,
      name: member.name || 'Unnamed record',
      text: member.text || 'Record details were not returned by the duplicate scan.',
      category: member.category || 'Fact',
      metadata: member.metadata || {}
    };
  }

  function renderDuplicateClusters() {
    const el = document.getElementById('dedup-clusters');
    if (!el) return;
    if (!duplicateClusters.length) { renderDuplicateEmptyState('No duplicate clusters found.'); return; }
    el.innerHTML = duplicateClusters.map((cluster, index) => {
      const ids = (cluster.members || []).map(m => m.id);
      if (!cluster.masterId || !ids.includes(cluster.masterId)) cluster.masterId = ids[0];
      const masterMember = (cluster.members || []).find(m => m.id === cluster.masterId) || {};
      const master = duplicateRecord(cluster.masterId, masterMember);
      if (cluster.selectedIds === undefined) cluster.selectedIds = [...ids];
      if (cluster.editName === undefined) cluster.editName = '';
      if (cluster.editText === undefined) cluster.editText = '';
      const records = ids.map(id => {
        const member = cluster.members.find(m => m.id === id) || {};
        const record = duplicateRecord(id, member);
        const isMaster = id === cluster.masterId;
        const isSelected = cluster.selectedIds.includes(id);
        const scope = [member.clientName, member.contextName].filter(Boolean).join(' / ');
        return `<div class="dedup-record${isMaster ? ' master' : ''}${isSelected ? '' : ' unselected'}">
          <div style="display:flex;gap:.4rem;align-items:center;margin-bottom:.45rem;">
            <input type="checkbox" value="${escHtml(id)}" ${isSelected ? 'checked' : ''} onchange="toggleDuplicateRecord(${index}, '${escHtml(id)}', this.checked)">
            <input type="radio" name="dedup-master-${index}" value="${escHtml(id)}" ${isMaster ? 'checked' : ''} onchange="setDuplicateMaster(${index}, this.value)">
            <span style="font-size:.7rem;color:var(--muted);">${isMaster ? 'MASTER' : 'candidate'}${isSelected ? '' : ' · excluded'}</span>
          </div>
          <div class="dedup-record-name">${escHtml(record.name || 'Unnamed')}</div>
          <div class="dedup-record-text">${escHtml(record.text || '')}</div>
          ${scope ? `<div class="dedup-record-scope">${escHtml(scope)}</div>` : ''}
        </div>`;
      }).join('');
      return `<div class="card dedup-cluster">
        <div class="dedup-cluster-header">
          <div class="dedup-cluster-title">Cluster ${index + 1} <span style="font-weight:400;color:var(--muted);">· ${ids.length} records</span></div>
          <div class="dedup-cluster-score">Average similarity: ${Number(cluster.avg_similarity || 0).toFixed(3)}</div>
        </div>
        <div class="dedup-records">${records}</div>
        <div class="dedup-editor">
          <div><label for="dedup-name-${index}">Merged title</label><input id="dedup-name-${index}" value="${escHtml(cluster.editName)}" oninput="updateDuplicateDraft(${index}, 'editName', this.value)"></div>
          <div><label for="dedup-text-${index}">Merged memory</label><textarea id="dedup-text-${index}" oninput="updateDuplicateDraft(${index}, 'editText', this.value)">${escHtml(cluster.editText)}</textarea></div>
        </div>
        <div style="display:flex;justify-content:flex-end;margin-top:.75rem;">
          <button class="btn btn-ghost btn-sm" onclick="generateDuplicateDraft(${index})">✨ Generate merge draft</button>
          <button class="btn btn-primary btn-sm" onclick="mergeDuplicateCluster(${index})" style="margin-left:.5rem;">🔀 Merge selected records</button>
        </div>
      </div>`;
    }).join('');
  }

  function setDuplicateMaster(index, id) {
    const cluster = duplicateClusters[index];
    if (!cluster) return;
    cluster.masterId = id;
    const record = duplicateRecord(id);
    renderDuplicateClusters();
  }

  function toggleDuplicateRecord(index, id, selected) {
    const cluster = duplicateClusters[index];
    if (!cluster) return;
    const selectedIds = new Set(cluster.selectedIds || []);
    if (selected) selectedIds.add(id); else selectedIds.delete(id);
    if (cluster.masterId === id && !selected) {
      const nextMaster = [...selectedIds][0];
      if (nextMaster) cluster.masterId = nextMaster;
    }
    cluster.selectedIds = [...selectedIds];
    renderDuplicateClusters();
  }

  async function generateDuplicateDraft(index) {
    const cluster = duplicateClusters[index];
    const factIds = cluster ? (cluster.selectedIds || []) : [];
    if (factIds.length < 2) {
      toast('⚠️ Select at least two records for the draft');
      return;
    }
    try {
      const draft = await api.post('duplicates/draft', {factIds});
      cluster.editName = draft.mergedName;
      cluster.editText = draft.mergedText;
      renderDuplicateClusters();
      toast('✨ Draft generated from selected records');
    } catch(e) {
      toast('⚠️ Could not generate merge draft');
    }
  }

  function updateDuplicateDraft(index, field, value) {
    if (duplicateClusters[index]) duplicateClusters[index][field] = value;
  }

  async function mergeDuplicateCluster(index) {
    const cluster = duplicateClusters[index];
    if (!cluster) return;
    const ids = cluster.selectedIds || [];
    const masterId = cluster.masterId || ids[0];
    const duplicateIds = ids.filter(id => id !== masterId);
    const mergedName = (cluster.editName || '').trim();
    const mergedText = (cluster.editText || '').trim();
    if (!masterId || !duplicateIds.length || !mergedName || !mergedText) {
      toast('⚠️ Choose a master and provide merged title and content');
      return;
    }
    if (!confirm(`Merge ${duplicateIds.length} record${duplicateIds.length === 1 ? '' : 's'} into “${mergedName}”? This deletes the duplicate records.`)) return;
    try {
      await api.post('duplicates/merge', {masterId, duplicateIds, mergedName, mergedText});
      toast('✅ Cluster merged');
      await loadMemories();
      await scanDuplicates();
    } catch(e) {
      toast('⚠️ Merge failed. No automatic retry was attempted.');
    }
  }



  // --- Per-fact deduplication -------------------------------------------
  //
  // The Service tab's dedup workflow is admin-only and category-wide. Asked
  // from a fact's own menu the question is narrower: "is *this* record a
  // duplicate of something?" So this scans the record's own category with the
  // service defaults, keeps only the clusters that actually contain the
  // source record, and renders the same review-first flow in a modal on the
  // Memories tab. Nothing merges without an explicit click and confirmation,
  // and the modal is self-contained on purpose -- routing a per-record action
  // through the admin-only Service tab would have made it unavailable to the
  // person whose record it is.
  let factDedupClusters = [];
  let factDedupSourceId = '';

  function closeFactDedup() {
    const el = document.getElementById('fact-dedup-overlay');
    if (el) el.remove();
    factDedupClusters = [];
    factDedupSourceId = '';
  }

  async function openFactDedup(id) {
    const rec = memories.find(m => m.id === id);
    if (!rec) { toast('⚠️ Reload the memory before deduplicating it'); return; }
    factDedupSourceId = id;
    factDedupClusters = [];
    let overlay = document.getElementById('fact-dedup-overlay');
    if (!overlay) {
      overlay = document.createElement('div');
      overlay.id = 'fact-dedup-overlay';
      overlay.className = 'fact-dedup-overlay';
      // Backdrop click closes; a click inside the box does not bubble to it.
      overlay.onclick = function (ev) { if (ev.target === overlay) closeFactDedup(); };
      document.body.appendChild(overlay);
    }
    overlay.innerHTML = `<div class="fact-dedup-box">
      <div class="fact-dedup-head">
        <strong>🧹 Deduplicate</strong>
        <span class="fact-dedup-sub">${escHtml(rec.name || 'Untitled')}</span>
        <button class="btn btn-sm btn-ghost" style="margin-left:auto;" onclick="closeFactDedup()">✕</button>
      </div>
      <p class="empty" style="padding:1rem 0;">Scanning for duplicates…</p>
    </div>`;
    let clusters = [];
    try {
      clusters = await api.get('duplicates?category=' + encodeURIComponent(rec.category || '') +
                               '&threshold=0.75&max_cluster=4') || [];
    } catch (e) {
      overlay.innerHTML = `<div class="fact-dedup-box">
        <div class="fact-dedup-head">
          <strong>🧹 Deduplicate</strong>
          <button class="btn btn-sm btn-ghost" style="margin-left:auto;" onclick="closeFactDedup()">✕</button>
        </div>
        <p class="empty" style="padding:1rem 0;">⚠️ Could not scan for duplicates.</p>
      </div>`;
      return;
    }
    // Closed, or another record's modal opened, while the scan was running.
    if (factDedupSourceId !== id) return;
    const mine = (clusters || []).filter(cl => (cl.members || []).some(m => m.id === id));
    if (!mine.length) {
      closeFactDedup();
      toast('🧹 No duplicates found for this record.');
      return;
    }
    factDedupClusters = mine.map(cl => {
      const members = cl.members || [];
      return {
        members,
        avg_similarity: cl.avg_similarity,
        selectedIds: members.map(m => m.id),
        masterId: id,
        editName: '',
        editText: '',
      };
    });
    renderFactDedupClusters();
  }

  function renderFactDedupClusters() {
    const overlay = document.getElementById('fact-dedup-overlay');
    if (!overlay) return;
    const rec = memories.find(m => m.id === factDedupSourceId);
    const title = escHtml(rec && rec.name ? rec.name : 'Untitled');
    const clusterHtml = factDedupClusters.map((cluster, index) => {
      const records = cluster.members.map(m => {
        const isMaster = cluster.masterId === m.id;
        const isSelected = cluster.selectedIds.indexOf(m.id) !== -1;
        return `<div class="dedup-record${isMaster ? ' master' : ''}${isSelected ? '' : ' unselected'}">
          <input type="checkbox" ${isSelected ? 'checked' : ''}
                 onchange="fdToggleRecord(${index}, '${m.id}', this.checked)">
          <input type="radio" name="fd-master-${index}" ${isMaster ? 'checked' : ''}
                 onchange="fdSetMaster(${index}, '${m.id}')" title="Use as master">
          <div style="min-width:0;flex:1;">
            <div class="dedup-record-name">${escHtml(m.name || 'Untitled')}</div>
            <div class="dedup-record-meta">${isMaster ? 'MASTER' : 'candidate'}${isSelected ? '' : ' · excluded'}${m.clientName ? ' · 🏢 ' + escHtml(m.clientName) : ''}${m.contextName ? ' · 📁 ' + escHtml(m.contextName) : ''}</div>
          </div>
        </div>`;
      }).join('');
      return `<div class="card dedup-cluster" style="margin-bottom:.75rem;">
        <div style="display:flex;justify-content:space-between;gap:.6rem;align-items:baseline;">
          <strong>Related cluster</strong>
          <span class="dedup-sim">Average similarity: ${Number(cluster.avg_similarity || 0).toFixed(3)}</span>
        </div>
        <div class="dedup-records">${records}</div>
        <div class="dedup-editor">
          <label class="dedup-label">Merged title</label>
          <input id="fd-name-${index}" type="text" value="${escHtml(cluster.editName || '')}"
                 oninput="fdUpdateDraft(${index}, 'editName', this.value)">
          <label class="dedup-label">Merged content</label>
          <textarea id="fd-text-${index}" rows="5"
                    oninput="fdUpdateDraft(${index}, 'editText', this.value)">${escHtml(cluster.editText || '')}</textarea>
        </div>
        <div style="display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.6rem;">
          <button class="btn btn-sm btn-ghost" onclick="fdGenerateDraft(${index})">✨ Generate merge draft</button>
          <button class="btn btn-sm btn-primary" onclick="fdMergeCluster(${index})">🔀 Merge selected records</button>
        </div>
      </div>`;
    }).join('');
    overlay.innerHTML = `<div class="fact-dedup-box">
      <div class="fact-dedup-head">
        <strong>🧹 Deduplicate</strong>
        <span class="fact-dedup-sub">${title}</span>
        <button class="btn btn-sm btn-ghost" style="margin-left:auto;" onclick="closeFactDedup()">✕</button>
      </div>
      <p style="color:var(--muted);font-size:.8rem;margin:0 0 .6rem 0;">
        ${factDedupClusters.length} cluster${factDedupClusters.length === 1 ? '' : 's'} containing this record.
        Pick one record as master, then generate and review the merged text before merging.
      </p>
      ${clusterHtml}
    </div>`;
  }

  function fdSetMaster(index, id) {
    const cluster = factDedupClusters[index];
    if (!cluster) return;
    cluster.masterId = id;
    if (cluster.selectedIds.indexOf(id) === -1) cluster.selectedIds.push(id);
    renderFactDedupClusters();
  }

  function fdToggleRecord(index, id, selected) {
    const cluster = factDedupClusters[index];
    if (!cluster) return;
    const ids = new Set(cluster.selectedIds);
    if (selected) ids.add(id); else ids.delete(id);
    if (cluster.masterId === id && !selected) {
      const next = [...ids][0];
      if (next) cluster.masterId = next;
    }
    cluster.selectedIds = [...ids];
    renderFactDedupClusters();
  }

  async function fdGenerateDraft(index) {
    const cluster = factDedupClusters[index];
    const factIds = cluster ? (cluster.selectedIds || []) : [];
    if (factIds.length < 2) { toast('⚠️ Select at least two records for the draft'); return; }
    try {
      const draft = await api.post('duplicates/draft', {factIds});
      cluster.editName = draft.mergedName;
      cluster.editText = draft.mergedText;
      renderFactDedupClusters();
      toast('✨ Draft generated from selected records');
    } catch (e) { toast('⚠️ Could not generate merge draft'); }
  }

  function fdUpdateDraft(index, field, value) {
    if (factDedupClusters[index]) factDedupClusters[index][field] = value;
  }

  async function fdMergeCluster(index) {
    const cluster = factDedupClusters[index];
    if (!cluster) return;
    const ids = cluster.selectedIds || [];
    const masterId = cluster.masterId || ids[0];
    const duplicateIds = ids.filter(id => id !== masterId);
    const mergedName = (cluster.editName || '').trim();
    const mergedText = (cluster.editText || '').trim();
    if (!masterId || !duplicateIds.length || !mergedName || !mergedText) {
      toast('⚠️ Choose a master and provide merged title and content');
      return;
    }
    if (!confirm(`Merge ${duplicateIds.length} record${duplicateIds.length === 1 ? '' : 's'} into “${mergedName}”? This deletes the duplicate records.`)) return;
    try {
      await api.post('duplicates/merge', {masterId, duplicateIds, mergedName, mergedText});
      closeFactDedup();
      toast('✅ Cluster merged');
      await loadMemories();
    } catch (e) { toast('⚠️ Merge failed. No automatic retry was attempted.'); }
  }

  // Declared at top of script to allow loadSessionState initialization

// The graph used to ignore the client/project selection entirely, so a scoped
// session still drew the whole vault. 'all' and 'active' are list-level
// shorthands, not node ids, so they must not be sent as one.
//
// 'unassigned' is a third shorthand, and it is sent as its own boolean rather
// than as a clientId: "no client" is not a node id, and inventing one would put
// a value on a parameter whose every other value is a real id.
function graphScopeParams() {
  const params = {};
  if (clientFilter === 'unassigned') params.unassigned = 1;
  else if (clientFilter && clientFilter !== 'all' && clientFilter !== 'active') params.clientId = clientFilter;
  if (contextFilter) params.contextId = contextFilter;
  return params;
}

// 'active' means "every client that is not archived", which is a node set the
// server cannot derive from a single id. Resolve it to real ids.
function graphScopeClientIds() {
  if (clientFilter === 'active') {
    return clientListCache.filter(c => c.active !== false && c.active !== 0).map(c => c.id);
  }
  // Under 'unassigned' there is no wanted-client set. Returning the sentinel
  // here would make the post-filter below look for a Client node with that id,
  // find nothing, and drop every record -- the opposite of the intent.
  if (clientFilter === 'unassigned') return [];
  if (clientFilter && clientFilter !== 'all') return [clientFilter];
  return [];
}

function nodeInCategory(n) {
  if (!activeGraphCategories || activeGraphCategories.size === 0) return true;
  if (n.label === 'Category') return activeGraphCategories.has(n.name);
  return activeGraphCategories.has(n.group);
}

  async function loadGraph() {
    const container = document.getElementById('graph-container');
    // Tear the previous graph down first, every time. A vis.Network owns its
    // canvas, its physics loop and its ResizeObserver until destroy() is called,
    // and the observer reads the *global* `network` — so an observer left behind
    // by the last load starts refitting this one. Six call sites reach
    // loadGraph, so a handful of reloads left a handful of observers, each of
    // which resized the canvas on every resize event; see initNetwork for how
    // that fed itself.
    destroyNetwork();
    const token = ++graphLoadToken;
    container.innerHTML = '<p class="empty">Loading graph...</p>';
    try {
      const data = await api.get('graph', graphScopeParams());
      // A newer load started while this one was waiting: it owns the container.
      if (token !== graphLoadToken) return;
      graphLoaded = true;


      container.innerHTML = '';

      let nodesToKeep = new Set();

      // 'active' spans several clients, which is not a single node id, so the
      // server cannot filter it. The scope edges are in the response, so resolve
      // it here: a record is in scope when it is joined to one of the wanted
      // client or context nodes. Direction-agnostic, because an edge is drawn
      // from either end depending on its arrow setting.
      //
      // This runs only for the list-level shorthands. A specific clientId is
      // now actually sent (api.get used to drop its params), so the server has
      // already filtered and applied the node cap to the scoped set -- without
      // that, the cap would be computed over the whole vault and the most
      // connected records could crowd out the ones the user asked for.
      const unassignedScope = clientFilter === 'unassigned';
      const wantedClients = new Set(graphScopeClientIds());
      const wantedContexts = new Set(contextFilter ? [contextFilter] : []);
      const labelById = {};
      for (const n of data.nodes) labelById[n.id] = n.label;
      graphRawLabelById = labelById;
      const scopeMembers = new Map();   // scope node id -> Set of record ids
      if (wantedClients.size || wantedContexts.size) {
        for (const e of data.edges) {
          for (const [a, b] of [[e.from, e.to], [e.to, e.from]]) {
            const la = labelById[a], lb = labelById[b];
            const wanted = (la === 'Client' && wantedClients.has(a))
                        || (la === 'Context' && wantedContexts.has(a));
            if (wanted && (lb === 'Fact' || lb === 'DiaryEntry')) {
              if (!scopeMembers.has(a)) scopeMembers.set(a, new Set());
              scopeMembers.get(a).add(b);
            }
          }
        }
      }
      const inSelectedScope = (n) => {
        if (n.label !== 'Fact' && n.label !== 'DiaryEntry') return true;
        if (unassignedScope) return true;   // the server filtered; see above
        if (!scopeMembers.size) return true;
        for (const ids of scopeMembers.values()) if (ids.has(n.id)) return true;
        return false;
      };

      const filteredDataNodes = data.nodes.filter(n => {
        if (n.label === 'Client') {
          if (wantedClients.size && !wantedClients.has(n.id)) return false;
          nodesToKeep.add(n.id);
          return true;
        }
        if (n.label === 'Context') {
          if (wantedContexts.size && !wantedContexts.has(n.id)) return false;
          nodesToKeep.add(n.id);
          return true;
        }
        if (!inSelectedScope(n)) return false;
        if (!nodeInCategory(n)) return false;
        nodesToKeep.add(n.id);
        return true;
      });

      graphData.nodes = new vis.DataSet(filteredDataNodes.map(n => ({
        id: n.id,
        label: n.label === 'Category' ? n.name : (n.label === 'DiaryEntry' ? n.name : truncateText(n.name, 20)),
        name: n.name,
        group: n.group,
        shape: n.label === 'Category' ? 'box' : (n.label === 'DiaryEntry' ? 'diamond' : 'dot'),
        size: n.label === 'Category' ? 20 : (n.label === 'DiaryEntry' ? 15 : 10),
        font: { size: 12, face: 'Inter' },
        color: n.label === 'DiaryEntry' ? { background: '#fbbf24', border: '#b45309' } : undefined
      })));

      const filteredEdges = data.edges.filter(e => nodesToKeep.has(e.from) && nodesToKeep.has(e.to));
      graphData.edges = new vis.DataSet(filteredEdges.map(e => ({
        from: e.from,
        to: e.to,
        label: e.label,
        font: { size: 10, align: 'middle' },
        arrows: 'to',
        color: { color: '#e5e7eb', highlight: '#4f46e5' }
      })));


      if (isBuildMode && buildGraphNodes.size > 0) {
        // Built from the scoped + category-filtered set, not data.nodes raw, or
        // build mode would re-introduce every node the filters just removed.
        const filteredNodes = new vis.DataSet(
          filteredDataNodes.filter(n => buildGraphNodes.has(n.id)).map(n => ({
            id: n.id,
            label: n.label === 'Category' ? n.name : (n.label === 'DiaryEntry' ? n.name : truncateText(n.name, 20)),
            name: n.name,
            group: n.group,
            shape: n.label === 'Category' ? 'box' : (n.label === 'DiaryEntry' ? 'diamond' : 'dot'),
            size: n.label === 'Category' ? 20 : (n.label === 'DiaryEntry' ? 15 : 10),
            font: { size: 12, face: 'Inter' },
            color: n.label === 'DiaryEntry' ? { background: '#fbbf24', border: '#b45309' } : undefined
          }))
        );
        const filteredEdges = new vis.DataSet(
          data.edges.filter(e => {
            return buildGraphNodes.has(e.from) && buildGraphNodes.has(e.to);
          }).map(e => ({
            from: e.from,
            to: e.to,
            label: e.label,
            font: { size: 10, align: 'middle' },
            arrows: 'to',
            color: { color: '#e5e7eb', highlight: '#4f46e5' }
          }))
        );
        initNetwork({ nodes: filteredNodes, edges: filteredEdges });
      } else if (isBuildMode && buildGraphNodes.size === 0) {
        const container = document.getElementById('graph-container');
        container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
      } else {
        initNetwork(graphData);
      }

      // The server caps the graph so vis.js is not handed thousands of nodes.
      // Saying so is the difference between "this is the graph" and "you are
      // looking at a fragment of it and did not know".
      const banner = document.getElementById('graph-truncation-note');
      if (banner) {
        if (data.truncated) {
          const shown = filteredDataNodes.length;
          banner.style.display = '';
          banner.innerHTML = 'Showing the <strong>' + shown + ' most connected</strong> of ' +
            (data.total || 0) + ' records in scope. Raise <code>MEM_GRAPH_MAX_NODES</code> ' +
            'or narrow the client / project / category filter to see more.';
        } else {
          banner.style.display = 'none';
          banner.innerHTML = '';
        }
      }
    } catch(e) {
      const container = document.getElementById('graph-container');
      container.innerHTML = '<p class="empty">⚠️ Error loading graph.</p>';
    }
  }

  function initNetwork(data) {
    const container = document.getElementById('graph-container');

    const options = {
      nodes: { borderWidth: 1, shadow: true },
      edges: { width: 1, smooth: { type: 'continuous' } },
      physics: {
        enabled: true,
        barnesHut: { gravitationalConstant: -2000, centralGravity: 0.3, springLength: 95 },
        stabilization: { iterations: 150 }
      },
      interaction: { hover: true, tooltipDelay: 200 }
    };

    network = new vis.Network(container, data, options);

    // Wait for physics to stabilize before allowing focus operations
    network.once('stabilizationIterationsDone', function() {
      network._stabilized = true;
    });

    // A plain click shows the read-only detail panel for the selected record.
    // No camera move here — that is focus()'s job (openInGraph / showOnMap);
    // double-click still navigates to the record.
    network.on("click", function (params) {
      if (params.nodes.length === 0) { hideGraphItemPanel(); return; }
      showGraphItemPanel(params.nodes[0]);
    });

    network.on("doubleClick", function (params) {
      if (params.nodes.length > 0) {
        const nodeId = params.nodes[0];
        let isDiary = false;
        if (graphData && graphData.nodes) {
          try {
            const nodeData = graphData.nodes.get(nodeId);
            if (nodeData && nodeData.label === 'DiaryEntry') isDiary = true;
          } catch(e) {}
        }

        if (isDiary) {
          switchTab('diary');
          selectDiaryEntry(nodeId);
        } else {
          const m = memories.find(x => x.id === nodeId);
          if (m) {
            jumpToMemory(nodeId);
          }
        }
      }
    });

    network.on("oncontext", function (params) {
      params.event.preventDefault();
      params.event.stopPropagation();
      if (params.nodes.length === 0) return;
      const nodeId = params.nodes[0];

      // Use native event for positioning
      const nativeEvent = params.event.originalEvent || params.event;
      showContextMenu(nativeEvent, nodeId);
    });

    // `oncontext` is a right-click, which a phone has no way to produce.
    // vis fires `hold` on long-press for touch, so the build-graph menu is
    // otherwise unreachable without a mouse. Guarded on the pointer type so
    // a desktop long-press does not open it as well.
    network.on("hold", function (params) {
      const src = params.event && (params.event.originalEvent || params.event);
      const type = src && (src.pointerType || src.type || "");
      if (type !== "touch" && src && src.pointerType !== undefined) return;
      if (params.nodes.length === 0) return;
      const nativeEvent = src || { clientX: 0, clientY: 0 };
      showContextMenu(nativeEvent, params.nodes[0]);
    });

    // Refit on a width change, and nothing else.
    //
    // vis sizes its own canvas: `autoResize` defaults to true, so vis installs
    // its own ResizeObserver on its frame and calls `setSize()` for us. What it
    // does not do is re-frame the graph, so after the layout stacks below 900px
    // -- where the canvas changes width and the graph ends up off the visible
    // area -- this is what brings it back.
    //
    // `network.redraw()` used to sit here and it is NOT a repaint. vis's
    // `redraw()` is `emit("setSize")` followed by a draw: `setSize()` rewrites
    // the canvas backing store from `clientWidth`/`clientHeight`, and sets the
    // frame's height to `100%` -- a percentage, which resolves to `auto` when
    // the container's height is content-derived. It is: `.graph-main` is a flex
    // item in a row with no height of its own, so `#graph-container` takes its
    // height from the canvas inside it. So each pass read `clientHeight`, wrote it
    // back as `Math.round(clientHeight * devicePixelRatio)`, and fed the result
    // straight into the next pass. On a 1x display that is a fixed point and
    // nothing is visible; on a HiDPI one it is a ~1.25x growth per pass, so the
    // canvas -- and the page holding it -- grew without bound, which is the
    // 'the page is resized constantly' report. Calling a resize-observing
    // handler that resizes is the loop, whichever axis it resizes.
    //
    // Width only, and at most once per distinct width, for the same reason:
    // `ResizeObserver` delivers an entry for the change the handler itself
    // caused. The stacking case that motivates the observer changes the
    // *width*, so the width gate keeps the feature and drops the loop.
    if (typeof ResizeObserver !== 'undefined') {
      let lastWidth = container.clientWidth;
      graphResizeObserver = new ResizeObserver(function () {
        if (!network || !container.isConnected) return;
        const width = container.clientWidth;
        if (width === lastWidth) return;
        lastWidth = width;
        network.fit({ animation: false });
      });
      graphResizeObserver.observe(container);
    } else {
      let lastWidth = container.clientWidth;
      window.addEventListener('resize', function () {
        if (!network || !container.offsetParent) return;
        const width = container.clientWidth;
        if (width === lastWidth) return;
        lastWidth = width;
        network.fit({ animation: false });
      });
    }
  }

  function setGraphMode(mode) {
    isBuildMode = (mode === 'build');

    document.getElementById('mode-full').classList.toggle('active', mode === 'full');
    document.getElementById('mode-build').classList.toggle('active', mode === 'build');
    document.getElementById('build-status').style.display = isBuildMode ? '' : 'none';
    document.getElementById('clear-build-btn').style.display = isBuildMode ? '' : 'none';

    if (graphLoaded && graphData.nodes && graphData.edges) {
      rebuildNetwork();
    } else if (!graphLoaded) {
      loadGraph();
    }
    saveSessionState();
  }

  function destroyNetwork() {
    // The observer closes over the *global* `network`, not over the instance it
    // was created for, so a stale observer would happily refit the newest one.
    // Both halves are load-bearing: an observer alone keeps a detached canvas
    // being redrawn, and a network alone keeps its physics loop and canvas
    // listeners alive.
    if (graphResizeObserver) { graphResizeObserver.disconnect(); graphResizeObserver = null; }
    if (network) { network.destroy(); network = null; }
  }

  function rebuildNetwork() {
    destroyNetwork();

    if (isBuildMode && buildGraphNodes.size === 0) {
      const container = document.getElementById('graph-container');
      container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
      return;
    }

    if (isBuildMode && buildGraphNodes.size > 0) {
      const fullData = { nodes: graphData.nodes, edges: graphData.edges };
      const filteredNodes = new vis.DataSet(
        fullData.nodes.get().filter(n => buildGraphNodes.has(n.id)).map(n => ({
          id: n.id,
          label: n.label,
          name: n.name,
          group: n.group,
          shape: n.shape,
          size: n.size,
          font: n.font
        }))
      );
      const filteredEdges = new vis.DataSet(
        fullData.edges.get().filter(e => {
          return buildGraphNodes.has(e.from) && buildGraphNodes.has(e.to);
        }).map(e => ({
          from: e.from,
          to: e.to,
          label: e.label,
          font: e.font,
          arrows: e.arrows,
          color: e.color
        }))
      );
      initNetwork({ nodes: filteredNodes, edges: filteredEdges });
    } else {
      initNetwork(graphData);
    }
  }

  function clearBuildGraph() {
    if (!confirm('Clear all nodes from the build graph?')) return;
    buildGraphNodes.clear();
    buildGraphEdges.clear();
    const container = document.getElementById('graph-container');
    container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
    updateBuildStatus();
    saveSessionState();
  }

  function updateBuildStatus() {
    const statusEl = document.getElementById('build-status');
    if (buildGraphNodes.size > 0) {
      statusEl.innerHTML = '<span class="count">' + buildGraphNodes.size + '</span> node' + (buildGraphNodes.size !== 1 ? 's' : '') + ' on map';
    } else {
      statusEl.innerHTML = '';
    }
  }

let contextMenu = null;
  let currentContextNodeData = null;

  function showContextMenu(event, nodeId) {
    hideContextMenu();

    const x = event.clientX || event.pageX || 100;
    const y = event.clientY || event.pageY || 100;

    // Find node data from graphData first, then memories as fallback
    let nodeData = null;
    if (graphData && graphData.nodes) {
      try { nodeData = graphData.nodes.get(nodeId); } catch(e) {}
    }
    if (!nodeData) {
      nodeData = memories.find(m => m.id === nodeId);
    }
    if (!nodeData) {
      console.warn('[ContextMenu] Node not found:', nodeId);
      return;
    }

    contextMenu = document.createElement('div');
    contextMenu.className = 'context-menu';
    // Append before measuring, and clamp against the menu's real size. The
    // old Math.min(x, innerWidth - 200) assumed a >=200px viewport, so on a
    // phone the right edge ran off the screen and a tap in the left margin
    // produced a negative left.
    contextMenu.innerHTML = `
      <div class="context-menu-item" onclick="goToFact('${nodeId}')">📖 Go to fact</div>
      <div class="context-menu-separator"></div>
      <div class="context-menu-item" onclick="addToBuildGraph('${nodeId}')">📍 Show on map</div>
      <div class="context-menu-item" onclick="showAllConnected('${nodeId}')">🔗 Show all connected</div>
      <div class="context-menu-separator"></div>
      <div class="context-menu-item" onclick="removeNodeFromBuild('${nodeId}')">🗑️ Remove from map</div>
    `;

    document.body.appendChild(contextMenu);

    const menuW = contextMenu.offsetWidth;
    const menuH = contextMenu.offsetHeight;
    const margin = 8;
    contextMenu.style.left = Math.max(margin, Math.min(x, window.innerWidth - menuW - margin)) + 'px';
    contextMenu.style.top = Math.max(margin, Math.min(y, window.innerHeight - menuH - margin)) + 'px';

    currentContextNodeData = nodeData;

    // Use capture to catch clicks outside the menu
    setTimeout(() => {
      document.addEventListener('click', hideContextMenu, { capture: true });
      document.addEventListener('contextmenu', hideContextMenu, { capture: true });
    }, 0);
  }

  function hideContextMenu() {
    if (contextMenu) {
      contextMenu.remove();
      contextMenu = null;
      currentContextNodeData = null;
    }
    document.removeEventListener('click', hideContextMenu, { capture: true });
    document.removeEventListener('contextmenu', hideContextMenu, { capture: true });
  }

  // ---------------------------------------------------------------------------
  // Generic item-level hamburger menu used by fact pane and diary view.
  // items: [{icon, label, action, danger, separator}] — separator:true = divider
  // ---------------------------------------------------------------------------
  let _itemMenu = null;
  function _hideItemMenu() {
    if (_itemMenu) { _itemMenu.remove(); _itemMenu = null; }
    document.removeEventListener('click', _hideItemMenu, { capture: true });
  }

  function showItemMenu(anchorEl, items) {
    _hideItemMenu();
    const rect = anchorEl.getBoundingClientRect();
    const menu = document.createElement('div');
    menu.className = 'context-menu';
    menu.style.position = 'fixed';
    menu.style.minWidth = '200px';

    let html = '';
    for (const item of items) {
      if (item.separator) {
        html += `<div class="context-menu-separator"></div>`;
      } else {
        const dangerStyle = item.danger ? 'color:var(--danger,#e53935);' : '';
        html += `<div class="context-menu-item" style="${dangerStyle}" data-action="${escHtml(item.action)}">${item.icon ? item.icon + ' ' : ''}${escHtml(item.label)}</div>`;
      }
    }
    menu.innerHTML = html;

    document.body.appendChild(menu);

    // Position: below anchor, right-aligned, flip up if near bottom
    const mh = menu.offsetHeight || 220;
    const mw = menu.offsetWidth  || 200;
    let top = rect.bottom + 4;
    let left = rect.right - mw;
    if (top + mh > window.innerHeight - 8) top = rect.top - mh - 4;
    if (left < 4) left = 4;
    menu.style.top  = top  + 'px';
    menu.style.left = left + 'px';

    // Wire up clicks
    menu.addEventListener('click', (e) => {
      const el = e.target.closest('.context-menu-item');
      if (!el) return;
      _hideItemMenu();
      const action = el.dataset.action;
      const fn = window[action];
      if (typeof fn === 'function') fn();
    });

    _itemMenu = menu;
    setTimeout(() => {
      document.addEventListener('click', _hideItemMenu, { capture: true });
    }, 0);
  }

  async function goToFact(nodeId) {
    hideContextMenu();
    jumpToMemory(nodeId);
  }

  async function addToBuildGraph(nodeId) {
    hideContextMenu();
    switchTab('graph');

    // Force build mode if not already
    if (!isBuildMode) {
      setGraphMode('build');
    }

    await showOnMap(nodeId);
  }

  async function showOnMap(id) {
    if (!isBuildMode) {
      switchTab('graph');
      openInGraph(id);
      return;
    }

    if (!graphLoaded || !network) {
      await loadGraph();
    }

    // Wait for network to be ready
    if (network && !network._stabilized) {
      await new Promise(resolve => {
        const check = () => {
          if (network._stabilized) resolve();
          else setTimeout(check, 200);
        };
        check();
      });
    }

    if (buildGraphNodes.has(id)) {
      if (network) {
        network.focus(id, { scale: 1.5, offset: graphLeftFocusOffset(), animation: { duration: 1000, easingFunction: 'easeInOutQuad' } });
        network.selectNodes([id]);
      }
      showGraphItemPanel(id);
      toast('Node already on map');
      return;
    }

    try {
      const scope = graphScopeParams();
      const focusData = await api.get('graph/focus/' + id, scope);

      buildGraphNodes.add(focusData.center.id);

      // "Show all connected" must add only what the current filters admit,
      // otherwise picking a client and then expanding a node quietly brings
      // back everything that filter was hiding.
      const hiddenByCategory = [];
      const newNodes = [];
      for (const node of focusData.nodes) {
        if (buildGraphNodes.has(node.id)) continue;
        if (!nodeInCategory(node)) { hiddenByCategory.push(node.name || node.id); continue; }
        buildGraphNodes.add(node.id);
        newNodes.push({
          id: node.id,
          label: truncateText(node.name, 20),
          name: node.name,
          group: node.category,
          shape: 'dot',
          size: 10,
          font: { size: 12, face: 'Inter' }
        });
      }

      const connData = await api.get('graph/connections/' + id);

      for (const [relType, connections] of Object.entries(connData)) {
        for (const conn of connections) {
          if (buildGraphNodes.has(conn.id)) continue;
          if (!nodeInCategory(conn)) { hiddenByCategory.push(conn.name || conn.id); continue; }
          buildGraphNodes.add(conn.id);
          newNodes.push({
            id: conn.id,
            label: truncateText(conn.name, 20),
            name: conn.name,
            group: conn.category,
            shape: 'dot',
            size: 10,
            font: { size: 12, face: 'Inter' }
          });
        }
      }

      updateBuildStatus();

      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(id, { scale: 1.5, offset: graphLeftFocusOffset(), animation: { duration: 1000, easingFunction: 'easeInOutQuad' } });
          network.selectNodes([id]);
        }
        showGraphItemPanel(id);
      }, 300);

      toast('📍 Added to map'
        + (hiddenByCategory.length ? ' (' + hiddenByCategory.length + ' hidden by the category filter)' : ''));
    } catch(e) {
      toast('⚠️ Error loading node: ' + e.message);
    }
  }

  async function showAllConnected(nodeId) {
    hideContextMenu();

    // Ensure network is ready
    if (!graphLoaded || !network) await loadGraph();
    if (network && !network._stabilized) {
      await new Promise(resolve => {
        const check = () => {
          if (network._stabilized) resolve();
          else setTimeout(check, 200);
        };
        check();
      });
    }

    try {
      const neighbors = await api.get('graph/neighbors/' + nodeId, graphScopeParams());

      // The category filter applies here too. It never did, which is why
      // "show all connected" pulled in nodes the user had just filtered out.
      let addedCount = 0;
      let skipped = 0;
      for (const neighbor of neighbors) {
        if (buildGraphNodes.has(neighbor.id)) continue;
        if (!nodeInCategory(neighbor)) { skipped++; continue; }
        buildGraphNodes.add(neighbor.id);
        addedCount++;
      }

      updateBuildStatus();
      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(nodeId, { scale: 1.2, offset: graphLeftFocusOffset(), animation: { duration: 800, easingFunction: 'easeInOutQuad' } });
        }
      }, 500);

      if (addedCount === 0 && skipped > 0) {
        toast('🔗 Nothing added — all ' + skipped + ' connected node' + (skipped !== 1 ? 's are' : ' is') + ' outside the selected categories');
      } else {
        toast('🔗 Added ' + addedCount + ' connected node' + (addedCount !== 1 ? 's' : '')
          + (skipped ? ' (' + skipped + ' outside the selected categories)' : ''));
      }
    } catch(e) {
      toast('⚠️ Error: ' + e.message);
    }
  }

  async function showConnectionType(nodeId, relType) {
    hideContextMenu();

    try {
      const connections = await api.get('graph/connections/' + nodeId, graphScopeParams());
      const connList = connections[relType] || [];

      let addedCount = 0;
      let skipped = 0;
      for (const conn of connList) {
        if (buildGraphNodes.has(conn.id)) continue;
        if (!nodeInCategory(conn)) { skipped++; continue; }
        buildGraphNodes.add(conn.id);
        addedCount++;
      }

      updateBuildStatus();
      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(nodeId, { scale: 1.2, offset: graphLeftFocusOffset(), animation: { duration: 800, easingFunction: 'easeInOutQuad' } });
        }
      }, 300);

      toast(`🔗 Added ${addedCount} node${addedCount !== 1 ? 's' : ''} via ${relType}`
        + (skipped ? ` (${skipped} outside the selected categories)` : ''));
    } catch(e) {
      toast('⚠️ Error: ' + e.message);
    }
  }

  function removeNodeFromBuild(nodeId) {
    hideContextMenu();
    buildGraphNodes.delete(nodeId);
    buildGraphEdges.delete(nodeId);
    updateBuildStatus();
    rebuildNetwork();
    saveSessionState();
    toast('🗑️ Node removed from graph');
  }

  function truncateText(text, maxLen) {
    if (!text) return "";
    return text.length > maxLen ? text.substring(0, maxLen) + '...' : text;
  }

  function escHtml(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

  (async () => {
    try { const info = await api.get('whoami'); document.getElementById('user-badge').textContent = '👤 ' + info.user; } catch(_) {}
    // The two forms whose markup ships with the page rather than being
    // rendered by a function: their toolbars are mounted onto the static
    // textareas once, here.
    mdEditorMount('new-text');
    mdEditorMount('diary-content');
    loadMemories();
  })();
  /* ---- sharing dialog ---------------------------------------------------
     Every call goes through shareRun(): apiFail REJECTS on a non-2xx, so an
     unwrapped await here produced a silent no-op -- a button that appeared
     dead rather than one that reported why it failed. Errors are surfaced in
     the footer status line and as a toast, never swallowed. */
  let _shareTarget = null;
  const SHARE_PERM_LABEL = { read: 'Read only', write: 'Read & write' };

  function shareStatus(msg, kind) {
    const el = document.getElementById('share-status');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'share-status' + (kind ? ' ' + kind : '');
  }

  async function shareRun(btn, fn, okMsg) {
    const label = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; }
    shareStatus('Working\u2026');
    try {
      await fn();
      shareStatus(okMsg || '', 'ok');
    } catch (e) {
      const why = (e && (e.detail || e.message)) || 'Request failed';
      shareStatus(why, 'err');
      toast('\u26a0\ufe0f ' + why);
      console.error('[share]', e);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = label; }
    }
  }

  function openShareDialog(type, id, name) {
    _shareTarget = { type: type, id: id, name: name };
    document.getElementById('share-title').textContent =
      'Share ' + (type === 'context' ? 'project' : 'client') + ': ' + (name || '');
    document.getElementById('share-result').hidden = true;
    document.getElementById('share-add-user').value = '';
    shareStatus('');
    const ov = document.getElementById('share-overlay');
    ov.hidden = false;
    loadShareGrants();
    loadShareLinks();
    const first = document.getElementById('share-add-user');
    if (first) first.focus();
  }

  function closeShareDialog() {
    document.getElementById('share-overlay').hidden = true;
    _shareTarget = null;
  }

  // Escape closes the dialog only when the keypress came from inside it.
  //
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

  async function createShareLink() {
    if (!_shareTarget) return;
    const btn = document.getElementById('share-create-btn');
    const body = {
      targetType: _shareTarget.type,
      targetId: _shareTarget.id,
      permission: document.getElementById('share-perm').value
    };
    const days = document.getElementById('share-days').value.trim();
    const uses = document.getElementById('share-uses').value.trim();
    if (days) body.expiresInDays = parseInt(days, 10);
    else body.neverExpires = true;
    if (uses) body.maxUses = parseInt(uses, 10);

    await shareRun(btn, async () => {
      const r = await api.post('share/links', body);
      const box = document.getElementById('share-result');
      const url = r.acceptUrl || (location.origin + '/share/' + r.token);
      box.hidden = false;
      box.innerHTML = '<strong>Share link</strong> (shown once):<br><code>' + escHtml(url) + '</code> ' +
        '<button class="btn btn-sm" onclick="copyShareLink(\'' + escHtml(url) + '\')">Copy</button>';
      loadShareLinks();
    }, 'Link created');
  }

  function copyShareLink(url) {
    const done = () => toast('\ud83d\udccb Link copied');
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(url).then(done, () => toast('Copy failed \u2014 select the link instead', 'err'));
    } else {
      const ta = document.createElement('textarea');
      ta.value = url; document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); done(); } catch (_) { toast('Copy failed', 'err'); }
      ta.remove();
    }
  }

  async function loadShareLinks() {
    if (!_shareTarget) return;
    const el = document.getElementById('share-links-list');
    try {
      const r = await api.get('share/links', { targetType: _shareTarget.type, targetId: _shareTarget.id });
      const links = (r && r.links) ? r.links : [];
      if (!links.length) { el.innerHTML = '<div class="share-empty">No links yet.</div>'; return; }
      el.innerHTML = links.map(function (l) {
        const uses = l.max_uses ? (l.use_count + '/' + l.max_uses) : (l.use_count + ' use(s)');
        const dead = l.status !== 'active';
        const exp = l.expires_at ? (' \u00b7 expires ' + new Date(l.expires_at * 1000).toLocaleDateString()) : ' \u00b7 never expires';
        return '<div class="share-rowline"' + (dead ? ' style="opacity:.55;"' : '') + '>' +
          '<span class="share-name">' + escHtml(l.token_prefix || '???') + ' \u00b7 ' +
            escHtml(SHARE_PERM_LABEL[l.permission] || l.permission) + exp + '</span>' +
          '<span class="share-empty">' + escHtml(l.status) + ' \u00b7 ' + escHtml(uses) + '</span>' +
          (dead ? '' : '<button class="btn btn-sm btn-danger" onclick="revokeShareLink(\'' + l.id + '\', this)">Revoke</button>') +
          '</div>';
      }).join('');
    } catch (e) {
      el.innerHTML = '<div class="share-empty">\u26a0\ufe0f ' + escHtml((e && (e.detail || e.message)) || 'could not load') + '</div>';
    }
  }

  async function revokeShareLink(id, btn) {
    await shareRun(btn, async () => {
      await api.delete('share/links/' + id);
      await loadShareLinks();
    }, 'Link revoked');
  }

  async function loadShareGrants() {
    if (!_shareTarget) return;
    const el = document.getElementById('share-grants-list');
    try {
      const r = await api.get('share/grants', { targetType: _shareTarget.type, targetId: _shareTarget.id });
      const grants = (r && r.grants) ? r.grants : [];
      if (!grants.length) { el.innerHTML = '<div class="share-empty">Nobody has access.</div>'; return; }
      el.innerHTML = grants.map(function (g) {
        const dead = g.status !== 'active';
        const permSel = '<select onchange="changeShareGrant(\'' + g.id + '\', this.value, this)">' +
          '<option value="read"' + (g.permission === 'read' ? ' selected' : '') + '>Read only</option>' +
          '<option value="write"' + (g.permission === 'write' ? ' selected' : '') + '>Read &amp; write</option></select>';
        return '<div class="share-rowline"' + (dead ? ' style="opacity:.55;"' : '') + '>' +
          '<span class="share-name">\ud83d\udc65 ' + escHtml(g.grantee_user_id || '') +
            (dead ? ' <em>(revoked)</em>' : '') + '</span>' +
          (dead ? '' : permSel) +
          (dead ? '' : '<button class="btn btn-sm btn-danger" onclick="revokeShareGrant(\'' + g.id + '\', this)">Revoke</button>') +
          '</div>';
      }).join('');
    } catch (e) {
      el.innerHTML = '<div class="share-empty">\u26a0\ufe0f ' + escHtml((e && (e.detail || e.message)) || 'could not load') + '</div>';
    }
  }

  async function addShareGrant() {
    if (!_shareTarget) return;
    const input = document.getElementById('share-add-user');
    const btn = document.getElementById('share-add-btn');
    const username = input.value.trim();
    if (!username) { shareStatus('Enter an account name first', 'err'); return; }
    await shareRun(btn, async () => {
      await api.post('share/grants', {
        targetType: _shareTarget.type,
        targetId: _shareTarget.id,
        username: username,
        permission: document.getElementById('share-add-perm').value
      });
      input.value = '';
      await loadShareGrants();
    }, 'Recipient added');
  }

  async function changeShareGrant(id, permission, sel) {
    // The select already shows the new value; on a failure the server's value
    // is the truth, so reload rather than guess what to restore.
    await shareRun(null, async () => {
      await api.put('share/grants/' + id, { permission: permission });
      await loadShareGrants();
    }, 'Permission updated');
  }

  async function revokeShareGrant(id, btn) {
    await shareRun(btn, async () => {
      await api.delete('share/grants/' + id);
      await loadShareGrants();
    }, 'Access revoked');
  }
