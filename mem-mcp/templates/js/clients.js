// clients.js - owns the clients UI: the client filter (renderClientFilterSelect, _cfUpdateBtn, _cfClear, _cfRenderPanel, _cfToggle, _cfClose, _cfApply, onClientFilterChange, toggleHideInactive), client loading and cards (loadClients, _renderClientCard), the shared-with-me and brief-phase helpers (loadSharedWithMe, _closeScopeBrief, setBriefStatus, briefPhaseLabel, briefUrl, renderBriefResult, onBriefJobEvent), the client/project actions (createClient, createProjectFor, deleteClient, deleteContext, toggleContext, toggleClient, toggleCrossClient, ensureClients, renameClient, renameContext) and the project-fill helpers (fillEpProjects, fillNewProjects, onNewClientChange, onEpClientChange, fillDeProjects, onDeClientChange), plus the briefJobScope state.
// expects from core.js: api, toast, toastApiError, the client state (clientFilter, contextFilter, hideInactiveClients, activeLetterFilter, clientListCache, clientActiveMap, SHARING_ENABLED), memories, activeTab, switchTab, saveSessionState, renderMemories, renderCategorySidebar, renderGraphCategorySidebar, renderAlphabetFilter, renderDiaryMonthPager, renderDiarySidebar, loadGraph, loadMyActions, marked and the Jinja consts; escHtml, resyncBrief and showScopeBrief are declared later in the page and only read at runtime.
// load-time rule: this file declares functions and its own top-level let state (briefJobScope) only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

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
        el.innerHTML = emptyState('No clients yet — add one above or they are created automatically from meeting transcriptions.', {icon: 'clients'});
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
          <button class="btn btn-sm btn-ghost" onclick="renameContext('${x.id}')">${icon('edit')} Rename</button>
          <button class="btn btn-sm btn-danger" onclick="deleteContext('${x.id}')" aria-label="Delete project">${icon('trash')}</button>`;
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
          <button class="btn btn-sm btn-ghost" onclick="renameClient('${c.id}')">${icon('edit')} Rename</button>
          <button class="btn btn-sm btn-danger" onclick="deleteClient('${c.id}')" aria-label="Delete client">${icon('trash')}</button>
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
