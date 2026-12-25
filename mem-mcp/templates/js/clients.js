// clients.js - owns the clients UI: the client filter (renderClientFilterSelect, _cfUpdateBtn, _cfClear, _cfRenderPanel, _cfToggle, _cfClose, _cfApply, onClientFilterChange, toggleHideInactive), client loading and the master-detail page (loadClients, _renderClientRow, _renderClientCard, renderClientDetail, selectClient, clientBack, _filterClientList, _clientMenuItems, _renderContextRow, _renderSharingSection, _clientGrants, _grantPermissionCell, renderClientSharing, loadClientSharing, changeClientGrant, revokeClientGrant, _renderCorrectionsSection, _renderDangerSection, _toggleClientMenu, _closeClientMenus, _positionClientMenu), the shared-with-me and brief-phase helpers (loadSharedWithMe, _closeScopeBrief, setBriefStatus, briefPhaseLabel, briefUrl, renderBriefResult, onBriefJobEvent), the client/project actions (createClient, createProjectFor, deleteClient, deleteContext, toggleContext, toggleClient, toggleCrossClient, ensureClients, renameClient, renameContext) and the project-fill helpers (fillEpProjects, fillNewProjects, onNewClientChange, onEpClientChange, fillDeProjects, onDeClientChange), plus the briefJobScope state.
// expects from core.js: api, toast, toastApiError, emptyState, the client state (clientFilter, contextFilter, hideInactiveClients, activeLetterFilter, clientListCache, clientActiveMap, SHARING_ENABLED), memories, activeTab, switchTab, saveSessionState, renderMemories, renderCategorySidebar, renderGraphCategorySidebar, renderAlphabetFilter, renderDiaryMonthPager, renderDiarySidebar, loadGraph, marked and the Jinja consts; escHtml, resyncBrief and showScopeBrief are declared later in the page and only read at runtime.
// load-time rule: this file declares functions and its own top-level let state (briefJobScope, _loadClientsInFlight) only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload. selectedClientId and selectedContextId live in core.js with the shared session state.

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


  // ── Clients: master-detail ──────────────────────────────────────────
  // The master pane is #client-list (one searchable row per client,
  // including the ones shared with us); the detail pane is #client-detail.
  // renderClientDetail(clientName) is the single entry point that paints
  // the detail: later sections (sharing, corrections) fill in their own
  // renderer rather than re-plumbing the selection. On a phone the layout
  // shows one pane at a time: selecting a row adds .detail-open, the back
  // button removes it.
  // selectedClientId and selectedContextId are declared in core.js so the
  // shared session snapshot can capture and restore them.

  function _clientById(id) {
    return (clientListCache || []).find(x => x.id === id) || null;
  }

  function _contextById(id) {
    for (const c of (clientListCache || [])) {
      for (const x of (c.contexts || [])) {
        if (x.id === id) return { client: c, context: x };
      }
    }
    return null;
  }

  function _filterClientList() {
    const inp = document.getElementById('client-search');
    const q = ((inp && inp.value) || '').trim().toLowerCase();
    document.querySelectorAll('#client-list .client-row-group').forEach(g => {
      g.hidden = !!q && !(g.dataset.name || '').includes(q);
    });
  }

  let _loadClientsInFlight = null;

  function loadClients() {
    if (_loadClientsInFlight) return _loadClientsInFlight;
    _loadClientsInFlight = (async () => {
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
        } else {
          el.innerHTML = clients.map(c => _renderClientRow(c)).join('');
        }
        _filterClientList();
        // A rename, a toggle or a delete comes back through here. Re-render the
        // open detail so it never shows the previous name or status; a deleted
        // selection falls back to the list.
        const selected = selectedClientId ? _clientById(selectedClientId) : null;
        if (selectedContextId && !_contextById(selectedContextId)) {
          selectedContextId = null;
        }
        if (selected) {
          renderClientDetail(selected.name);
        } else {
          selectedClientId = null;
          selectedContextId = null;
          renderClientDetail(null);
          const layout = document.querySelector('.clients-layout');
          if (layout) layout.classList.remove('detail-open');
        }
      } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load clients.</p>'; }
    })().finally(() => { _loadClientsInFlight = null; });
    return _loadClientsInFlight;
  }

  function _renderClientRow(c) {
    const on = c.effectiveActive !== false;
    const selected = c.id === selectedClientId && !selectedContextId;
    const badges = [
      c.statusPinned ? '<span class="badge badge-accent" title="Status pinned">📌</span>' : '',
      c.crossClient ? '<span class="badge" title="Cross-client">cross</span>' : '',
      c.shared ? `<span class="badge badge-success" title="Shared by ${escHtml(c.owner || '')}">🔗</span>` : '',
    ].join('');
    const ctxRows = (c.contexts || []).map(x => {
      const xon = x.effectiveActive !== false;
      const xselected = selectedContextId === x.id;
      return `<div class="client-tree-project${xselected ? ' selected' : ''}"
     data-context-id="${x.id}" data-client-id="${c.id}"
     onclick="selectContext('${x.id}', '${c.id}')">
  <span class="client-dot ${xon ? 'on' : 'off'}" aria-hidden="true"></span>
  <span class="client-row-name">${escHtml(x.name)}</span>
</div>`;
    }).join('');
    return `<div class="client-row-group" data-name="${escHtml((c.name || '').toLowerCase())}">
      <div class="client-row${selected ? ' selected' : ''}" data-client-id="${c.id}" onclick="selectClient('${c.id}')">
        <span class="client-dot ${on ? 'on' : 'off'}" aria-hidden="true"></span>
        <span class="client-row-name">${escHtml(c.name)}</span>
        <span class="client-row-badges">${badges}</span>
        <button class="menu-btn" type="button" aria-label="Actions for ${escHtml(c.name)}"
                onclick="event.stopPropagation(); _toggleClientMenu(this, 'client-menu-${c.id}')">${icon('menu')}</button>
      </div>
      <div class="menu" id="client-menu-${c.id}" hidden>${_clientMenuItems(c)}</div>
      <div class="client-tree-projects">${ctxRows}</div>
    </div>`;
  }

  // The `...` menu's contents. A shared client is somebody else's vault: the
  // menu shows who shared it and what we may do, never a write action.
  function _clientMenuItems(c) {
    if (c.shared) {
      return `<div class="menu-label">Shared by ${escHtml(c.owner || '')}</div>
        <div class="menu-label">${escHtml(c.permission === 'write' ? 'Read & write' : 'Read only')}</div>`;
    }
    const on = c.effectiveActive !== false;
    const clientActions = c.shared ? '' : `
      <button class="menu-item" onclick="createProjectFor('${c.id}')">${icon('plus')} Add project</button>
      <div class="menu-sep"></div>
      <button class="menu-item" onclick="renameClient('${c.id}')">${icon('edit')} Rename client</button>
      <button class="menu-item" onclick="toggleClient('${c.id}', ${on ? 'false' : 'true'})">${on ? 'Deactivate client' : 'Activate client'}</button>
      <button class="menu-item" onclick="toggleCrossClient('${c.id}', ${c.crossClient ? 'false' : 'true'})">${c.crossClient ? 'Un-cross client' : 'Mark cross-client'}</button>
      <button class="menu-item" onclick="openClientCorrections('${c.id}')">📖 Corrections</button>
      ${SHARING_ENABLED ? `<button class="menu-item" onclick="openShareDialog('client','${c.id}','${escHtml(c.name)}')">🔗 Share client</button>` : ''}
      <div class="menu-sep"></div>
      <button class="menu-item danger" onclick="deleteClient('${c.id}')">${icon('trash')} Delete client</button>`;
    return clientActions;
  }

  function _renderContextRow(x, c) {
    const xon = x.effectiveActive !== false;
    const xshared = x.shared
      ? `<span class="badge badge-success" title="Shared by ${escHtml(x.owner || '')}">🔗 shared (${escHtml(x.permission || 'read')})</span>`
      : '';
    const canWrite = !c.shared && !x.shared;
    const menuItems = canWrite ? `
      <button class="menu-item" onclick="toggleContext('${x.id}', ${xon ? 'false' : 'true'})">${xon ? 'Deactivate project' : 'Activate project'}</button>
      <button class="menu-item" onclick="renameContext('${x.id}')">${icon('edit')} Rename project</button>
      ${SHARING_ENABLED ? `<button class="menu-item" onclick="openShareDialog('context','${x.id}','${escHtml(x.name)}')">🔗 Share project</button>` : ''}
      <div class="menu-sep"></div>
      <button class="menu-item danger" onclick="deleteContext('${x.id}')">${icon('trash')} Delete project</button>` : '';
    return `<div class="client-ctx">
      <div class="client-ctx-row">
        <span class="client-dot ${xon ? 'on' : 'off'}" aria-hidden="true"></span>
        <span class="client-ctx-name" onclick="toggleScopeItems('ctx-${x.id}', 'context', '${x.id}')">${escHtml(x.name)}</span>
        ${xshared}
        ${menuItems ? `<button class="menu-btn" type="button" aria-label="Actions for ${escHtml(x.name)}"
                onclick="_toggleClientMenu(this, 'ctx-menu-${x.id}')">${icon('menu')}</button>
        <div class="menu" id="ctx-menu-${x.id}" hidden>${menuItems}</div>` : ''}
      </div>
      <div class="scope-items-panel" id="scope-items-ctx-${x.id}"></div>
    </div>`;
  }

  function _renderSharingSection(c) {
    if (!SHARING_ENABLED) return '<p class="client-muted">Sharing is disabled on this server.</p>';
    const head = c.shared
      ? `<p class="client-muted">Shared by ${escHtml(c.owner || '')} (${escHtml(c.permission === 'write' ? 'read & write' : 'read only')}).</p>`
      : `<div class="client-section-tools">
        <button class="btn btn-sm btn-ghost" onclick="openShareDialog('client','${c.id}','${escHtml(c.name)}')">🔗 Share this client</button>
      </div>`;
    return `${head}
      <div id="client-sharing-grants" data-client-id="${c.id}"><p class="client-muted">Loading grants…</p></div>`;
  }

  // ── Sharing section ────────────────────────────────────────────────
  // One table for the client and every project under it. An owner sees the
  // grants they handed out and can change or revoke them; a grantee sees the
  // grants they hold, read-only - a grant is not a licence to re-share, so
  // there is nothing on somebody else's client to edit.
  function _clientGrants(c, grants) {
    const ids = new Set([c.id]);
    (c.contexts || []).forEach(x => ids.add(x.id));
    return (grants || []).filter(g => ids.has(g.target_id));
  }

  function _grantPermissionCell(g, canEdit) {
    const dead = g.status === 'revoked';
    const label = escHtml(SHARE_PERM_LABEL[g.permission] || g.permission || '');
    if (!canEdit || dead) {
      return `<span class="client-muted">${label}${dead ? ' · revoked' : ''}</span>`;
    }
    return `<select onchange="changeClientGrant('${g.id}', this.value)">
        <option value="read"${g.permission === 'read' ? ' selected' : ''}>Read only</option>
        <option value="write"${g.permission === 'write' ? ' selected' : ''}>Read &amp; write</option>
      </select>
      <button class="btn btn-sm btn-danger" onclick="revokeClientGrant('${g.id}')">Revoke</button>`;
  }

  function renderClientSharing(c, grants) {
    const rows = _clientGrants(c, grants);
    const canEdit = !c.shared;
    if (!rows.length) {
      return `<p class="client-muted">${canEdit ? 'Nobody has access yet.' : 'No grants to show.'}</p>`;
    }
    return `<div class="grant-table-wrap"><table class="grant-table">
      <thead><tr><th>Target</th><th>Shared with</th><th>Permission</th></tr></thead>
      <tbody>${rows.map(g => `<tr${g.status === 'revoked' ? ' class="revoked"' : ''}>
        <td>${escHtml(_sharedTargetName(g.target_type, g.target_id))}</td>
        <td>${escHtml(g.grantee_user_id || '')}</td>
        <td>${_grantPermissionCell(g, canEdit)}</td>
      </tr>`).join('')}</tbody>
    </table></div>`;
  }

  async function loadClientSharing(c) {
    const el = document.getElementById('client-sharing-grants');
    if (!el || !SHARING_ENABLED) return;
    try {
      // The owner reads every grant they ever gave in one request and the
      // table filters to this client's subtree; a grantee reads their own
      // grants from the same route the "Shared with me" list uses.
      const r = c.shared ? await api.get('share/mine') : await api.get('share/grants');
      const grants = (r && r.grants) ? r.grants : [];
      el.innerHTML = renderClientSharing(c, grants);
    } catch (e) {
      el.innerHTML = '<p class="client-muted">⚠️ Could not load grants.</p>';
    }
  }

  async function _reloadClientSharing() {
    if (selectedContextId) {
      const found = _contextById(selectedContextId);
      if (found) { await loadContextSharing(found.context, found.client); return; }
    }
    const c = selectedClientId ? _clientById(selectedClientId) : null;
    if (c) await loadClientSharing(c);
  }

  async function changeClientGrant(id, permission) {
    try {
      await api.put('share/grants/' + id, { permission: permission });
      toast('Permission updated');
    } catch (e) {
      toastApiError(e, 'Could not change the permission');
    }
    await _reloadClientSharing();
  }

  async function revokeClientGrant(id) {
    if (!confirm('Revoke this access? The recipient loses it immediately.')) return;
    try {
      await api.delete('share/grants/' + id);
      toast('Access revoked');
    } catch (e) {
      toastApiError(e, 'Could not revoke the access');
    }
    await _reloadClientSharing();
  }

  function _renderCorrectionsSection(c) {
    if (c.shared) return '<p class="client-muted">Corrections belong to the client\'s owner.</p>';
    return `<div id="client-corrections-body" data-client-id="${c.id}">
        ${renderClientCorrections(c)}
      </div>`;
  }

  function _contextMenuItems(ctx, c) {
    if (ctx.shared || c.shared) {
      return `<div class="menu-label">Shared by ${escHtml(ctx.owner || c.owner || '')}</div>
        <div class="menu-label">${escHtml((ctx.permission || c.permission) === 'write' ? 'Read & write' : 'Read only')}</div>`;
    }
    const on = ctx.effectiveActive !== false;
    return `
      <button class="menu-item" onclick="renameContext('${ctx.id}')">${icon('edit')} Rename project</button>
      <button class="menu-item" onclick="toggleContext('${ctx.id}', ${on ? 'false' : 'true'})">${on ? 'Deactivate project' : 'Activate project'}</button>
      ${SHARING_ENABLED ? `<button class="menu-item" onclick="openShareDialog('context','${ctx.id}','${escHtml(ctx.name)}')">🔗 Share project</button>` : ''}
      <div class="menu-sep"></div>
      <button class="menu-item danger" onclick="deleteContext('${ctx.id}')">${icon('trash')} Delete project</button>`;
  }

  function _renderContextSharingSection(ctx, c) {
    if (!SHARING_ENABLED) return '<p class="client-muted">Sharing is disabled on this server.</p>';
    const head = (ctx.shared || c.shared)
      ? `<p class="client-muted">Shared by ${escHtml(ctx.owner || c.owner || '')} (${escHtml((ctx.permission || c.permission) === 'write' ? 'read & write' : 'read only')}).</p>`
      : `<div class="client-section-tools">
        <button class="btn btn-sm btn-ghost" onclick="openShareDialog('context','${ctx.id}','${escHtml(ctx.name)}')">🔗 Share this project</button>
      </div>`;
    return `${head}
      <div id="context-sharing-grants" data-context-id="${ctx.id}"><p class="client-muted">Loading grants…</p></div>`;
  }

  async function loadContextSharing(ctx, c) {
    const el = document.getElementById('context-sharing-grants');
    if (!el || !SHARING_ENABLED) return;
    try {
      const r = (ctx.shared || c.shared) ? await api.get('share/mine') : await api.get('share/grants');
      const grants = ((r && r.grants) ? r.grants : []).filter(g => g.target_id === ctx.id);
      const canEdit = !(ctx.shared || c.shared);
      if (!grants.length) {
        el.innerHTML = `<p class="client-muted">${canEdit ? 'Nobody has access yet.' : 'No grants to show.'}</p>`;
        return;
      }
      el.innerHTML = `<div class="grant-table-wrap"><table class="grant-table">
        <thead><tr><th>Target</th><th>Shared with</th><th>Permission</th></tr></thead>
        <tbody>${grants.map(g => `<tr${g.status === 'revoked' ? ' class="revoked"' : ''}>
          <td>${escHtml(_sharedTargetName(g.target_type, g.target_id))}</td>
          <td>${escHtml(g.grantee_user_id || '')}</td>
          <td>${_grantPermissionCell(g, canEdit)}</td>
        </tr>`).join('')}</tbody>
      </table></div>`;
    } catch (e) {
      el.innerHTML = '<p class="client-muted">⚠️ Could not load grants.</p>';
    }
  }

  function _renderContextCard(ctx, c) {
    const on = ctx.effectiveActive !== false;
    const chips = [
      `<span class="badge ${on ? 'badge-success' : ''}">${on ? '🟢 Active' : '⚪ Inactive'}</span>`,
      `<span class="badge">Project</span>`,
      (ctx.shared || c.shared) ? `<span class="badge badge-success" title="Shared">🔗 shared by ${escHtml(ctx.owner || c.owner || '')} (${escHtml(ctx.permission || c.permission || 'read')})</span>` : '',
    ].join('');
    return `
      <div class="client-detail-head">
        <div class="client-detail-title">
          <span class="client-dot ${on ? 'on' : 'off'}" aria-hidden="true"></span>
          <h2>${escHtml(ctx.name)}</h2>
        </div>
        <div class="client-detail-chips">${chips}</div>
        <div class="client-detail-actions">
          <button class="menu-btn" type="button" aria-label="Project actions"
                  onclick="_toggleClientMenu(this, 'detail-context-menu')">${icon('menu')}</button>
          <div class="menu" id="detail-context-menu" hidden>${_contextMenuItems(ctx, c)}</div>
        </div>
      </div>
      <div class="client-muted" style="margin:-.25rem 0 .5rem;">Client: ${escHtml(c.name || '')}</div>
      <div class="client-tabs">
        <button class="client-tab-btn active" data-tab="items" data-client-tab-btn="items" onclick="_switchClientTab('items')">Items</button>
        <button class="client-tab-btn" data-tab="sharing" data-client-tab-btn="sharing" onclick="_switchClientTab('sharing')">Sharing</button>
      </div>
      <div class="client-tab-panel" data-tab="items" data-client-tab-panel="items">
        <div class="scope-items-panel" id="scope-items-ctx-${ctx.id}"></div>
      </div>
      <div class="client-tab-panel" data-tab="sharing" data-client-tab-panel="sharing" hidden>
        ${_renderContextSharingSection(ctx, c)}
      </div>`;
  }

  function _renderDangerSection(c) {
    if (c.shared) {
      return '<p class="client-muted">This client was shared with you; only its owner can change or delete it.</p>';
    }
    const on = c.effectiveActive !== false;
    return `<div class="client-danger-actions">
        <button class="btn btn-sm btn-ghost" onclick="toggleClient('${c.id}', ${on ? 'false' : 'true'})">${on ? 'Deactivate client' : 'Activate client'}</button>
        <button class="btn btn-sm btn-danger" onclick="deleteClient('${c.id}')">${icon('trash')} Delete client</button>
      </div>`;
  }

  function _switchClientTab(tab, rootId) {
    const root = document.getElementById(rootId || 'client-detail');
    if (!root) return;
    root.querySelectorAll('[data-client-tab-btn]').forEach(b => b.classList.toggle('active', b.dataset.clientTabBtn === tab));
    root.querySelectorAll('[data-client-tab-panel]').forEach(p => { p.hidden = p.dataset.clientTabPanel !== tab; });
    if (tab === 'items') {
      const panel = root.querySelector('.scope-items-panel:not([data-loaded])');
      if (panel && panel.id) {
        const m = panel.id.match(/^scope-items-(cli|ctx)-(.+)$/);
        if (m) toggleScopeItems(m[1] === 'cli' ? 'cli-' + m[2] : 'ctx-' + m[2], m[1] === 'cli' ? 'client' : 'context', m[2]);
      }
    }
  }

  // The detail body for one client. Driven directly by the sharing tests, so
  // it stays a pure string renderer: no DOM reads, no state writes.
  function _renderClientCard(c) {
    const on = c.effectiveActive !== false;
    const chips = [
      `<span class="badge ${on ? 'badge-success' : ''}">${on ? '🟢 Active' : '⚪ Inactive'}</span>`,
      c.statusPinned ? '<span class="badge badge-accent">📌 Status pinned</span>' : '',
      c.crossClient ? '<span class="badge">Cross-client</span>' : '',
      c.shared ? `<span class="badge badge-success" title="Shared by ${escHtml(c.owner || '')}">🔗 shared by ${escHtml(c.owner || '')} (${escHtml(c.permission || 'read')})</span>` : '',
    ].join('');
    return `
      <div class="client-detail-head">
        <div class="client-detail-title">
          <span class="client-dot ${on ? 'on' : 'off'}" aria-hidden="true"></span>
          <h2>${escHtml(c.name)}</h2>
        </div>
        <div class="client-detail-chips">${chips}</div>
        <div class="client-detail-actions">
          <button class="menu-btn" type="button" aria-label="Client actions"
                  onclick="_toggleClientMenu(this, 'detail-client-menu')">${icon('menu')}</button>
          <div class="menu" id="detail-client-menu" hidden>${_clientMenuItems(c)}</div>
        </div>
      </div>
      <div class="client-tabs">
        <button class="client-tab-btn active" data-tab="items" data-client-tab-btn="items" onclick="_switchClientTab('items')">Items</button>
        <button class="client-tab-btn" data-tab="sharing" data-client-tab-btn="sharing" onclick="_switchClientTab('sharing')">Sharing</button>
        <button class="client-tab-btn" data-tab="corrections" data-client-tab-btn="corrections" onclick="_switchClientTab('corrections')">Corrections</button>
      </div>
      <div class="client-tab-panel" data-tab="items" data-client-tab-panel="items">
        <div class="scope-items-panel" id="scope-items-cli-${c.id}"></div>
      </div>
      <div class="client-tab-panel" data-tab="sharing" data-client-tab-panel="sharing" hidden>
        ${_renderSharingSection(c)}
      </div>
      <div class="client-tab-panel" data-tab="corrections" data-client-tab-panel="corrections" hidden>
        ${_renderCorrectionsSection(c)}
      </div>`;
  }

  // The one entry point for the detail pane. Accepts the client name (the
  // contract later sections call it with) and falls back to an id so a caller
  // holding a row's id does not need to resolve it first.
  function renderClientDetail(clientName) {
    const el = document.getElementById('client-detail');
    if (!el) return;
    const clients = clientListCache || [];
    const activeTabBtn = el.querySelector('[data-client-tab-btn].active');
    const prevKey = el.dataset.detailKey || '';
    const prevTab = activeTabBtn ? activeTabBtn.dataset.clientTabBtn : 'items';
    // Project selection takes precedence when a context is selected.
    if (selectedContextId && typeof _renderContextCard === 'function') {
      const found = _contextById(selectedContextId);
      if (found) {
        const detailKey = 'context:' + found.context.id;
        const activeTab = (prevKey === detailKey && prevTab) ? prevTab : 'items';
        el.innerHTML = _renderContextCard(found.context, found.client);
        el.dataset.detailKey = detailKey;
        _switchClientTab(activeTab);
        if (SHARING_ENABLED) loadContextSharing(found.context, found.client);
        return;
      }
      selectedContextId = null;
    }
    const c = !clientName ? null
      : (clients.find(x => x.name === clientName) || clients.find(x => x.id === clientName));
    const detailKey = c ? ('client:' + c.id) : '';
    const activeTab = (c && prevKey === detailKey && prevTab) ? prevTab : 'items';
    el.innerHTML = c ? _renderClientCard(c)
      : '<p class="empty">Select a client to see its details.</p>';
    el.dataset.detailKey = detailKey;
    if (!c) return;
    _switchClientTab(activeTab);
    // The sections paint their shell synchronously; the rows come from the
    // existing read routes, one request each, after the paint. A shared
    // client reads the grants they hold and has no corrections to edit.
    if (SHARING_ENABLED) loadClientSharing(c);
    if (!c.shared) loadInlineCorrections();
  }

  function selectContext(contextId, clientId) {
    const found = _contextById(contextId);
    if (!found) return;
    selectedClientId = clientId || (found.client && found.client.id) || null;
    selectedContextId = contextId;
    document.querySelectorAll('#client-list .client-row').forEach(r => {
      r.classList.toggle('selected', r.dataset.clientId === selectedClientId && !selectedContextId);
    });
    document.querySelectorAll('#client-list .client-tree-project').forEach(r => {
      r.classList.toggle('selected', r.dataset.contextId === contextId);
    });
    renderClientDetail(found.client ? found.client.name : selectedClientId);
    const layout = document.querySelector('.clients-layout');
    if (layout) layout.classList.add('detail-open');
    saveSessionState();
    pushViewHistory();
  }

  function selectClient(id) {
    const c = _clientById(id);
    if (!c) return;
    selectedClientId = id;
    selectedContextId = null;
    document.querySelectorAll('#client-list .client-row').forEach(r => {
      r.classList.toggle('selected', r.dataset.clientId === id);
    });
    document.querySelectorAll('#client-list .client-tree-project').forEach(r => {
      r.classList.toggle('selected', false);
    });
    renderClientDetail(c.name);
    const layout = document.querySelector('.clients-layout');
    if (layout) layout.classList.add('detail-open');
    saveSessionState();
    pushViewHistory();
  }

  function clientBack() {
    const layout = document.querySelector('.clients-layout');
    if (layout) layout.classList.remove('detail-open');
  }

  // ── The `...` row menu ──────────────────────────────────────────────
  // .menu is a fixed-position popover (dashboard.css); the row renders it
  // hidden next to itself and this pair shows/hides it under the trigger.
  function _toggleClientMenu(anchorEl, menuId) {
    const menu = document.getElementById(menuId);
    if (!menu) return;
    const wasOpen = !menu.hidden;
    _closeClientMenus();
    if (wasOpen) return;
    menu.hidden = false;
    _positionClientMenu(menu, anchorEl);
    setTimeout(() => document.addEventListener('click', _closeClientMenus, { capture: true }), 0);
  }

  function _closeClientMenus() {
    document.querySelectorAll('#page-clients .menu').forEach(m => { m.hidden = true; });
    document.removeEventListener('click', _closeClientMenus, { capture: true });
  }

  function _positionClientMenu(menu, anchorEl) {
    if (!anchorEl) return;
    const rect = anchorEl.getBoundingClientRect();
    const mh = menu.offsetHeight || 220;
    const mw = menu.offsetWidth || 200;
    const margin = 8;
    let top = rect.bottom + 4;
    if (top + mh > window.innerHeight - margin) top = Math.max(margin, rect.top - mh - 4);
    let left = rect.left;
    if (left + mw > window.innerWidth - margin) left = Math.max(margin, window.innerWidth - mw - margin);
    menu.style.top = top + 'px';
    menu.style.left = left + 'px';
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

  // A brief is a job now, so the panel tracks which scope it is showing and
  // updates its inline status/result area from the job's SSE events.
  let briefJobScope = null;  // {type, id, jobId} while a brief is active

  function _closeScopeBrief() {
    briefJobScope = null;
    document.querySelectorAll('.scope-items-panel.has-brief').forEach(p => p.classList.remove('has-brief'));
  }

  function setBriefStatus(phase, detail) {
    const el = document.getElementById('scope-brief-status');
    if (!el) return;
    const text = briefPhaseLabel(phase, detail);
    if (!text) return;
    const key = phase + '|' + (detail || '');
    const last = el.lastElementChild;
    if (last && last.dataset.key === key) return; // dedupe adjacent identical
    const row = document.createElement('div');
    row.dataset.key = key;
    row.style.padding = '.1rem 0';
    row.textContent = '• ' + text;
    el.appendChild(row);
    el.scrollTop = el.scrollHeight;
  }

  function briefPhaseLabel(phase, detail) {
    switch (phase) {
      case 'gathering': return 'Processing events and facts…';
      case 'writing': return 'Writing the brief…';
      case 'waiting': return 'Waiting for the recording to finish…';
      case 'looking_up': return 'Performing lookups…' + (detail ? ` (${detail})` : '');
      case 'continuing': return 'Continuing…';
      case 'done': return 'Ready.';
      case 'error': return '⚠️ ' + (detail || 'The brief failed.');
      default: return '';
    }
  }

  function briefUrl(type, id) {
    return type === 'client'
      ? 'clients/' + encodeURIComponent(id) + '/brief'
      : 'contexts/' + encodeURIComponent(id) + '/brief';
  }

  function renderBriefResult(data) {
    setBriefStatus('done', '');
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
    const panel = body.closest ? body.closest('.scope-items-panel') : null;
    if (panel) panel.classList.add('has-brief');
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
      setBriefStatus('error', data.error || 'The brief failed.');
      const body = document.getElementById('scope-brief-body');
      if (body) body.textContent = data.error || 'The brief failed.';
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
    const name = (prompt('New project name:') || '').trim();
    if (!clientId) { toast('Select a client first'); return; }
    if (!name) { return; }
    try {
      await api.post('contexts', {name, clientId});
      toast('✅ Project created');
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
