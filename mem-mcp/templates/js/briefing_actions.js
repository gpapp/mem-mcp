// briefing_actions.js - owns the brief and action UI: resyncBrief, showScopeBrief, toggleScopeItems, _switchScopeTab, renderActionRows, renderActionTable, openActionSource, loadMyActions, createActionItem and completeActionItem.
// expects from core.js: api, toast, toastApiError, switchTab, clientFilter, contextFilter, memPassesScope and the brief helpers from clients.js (briefJobScope, briefUrl, renderBriefResult, setBriefStatus, _closeScopeBrief); escHtml and selectDiaryEntry are declared later and only read at runtime; showFactInMemories and startFactEditById come from core.js.
// load-time rule: this file declares functions only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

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
          // The edit button is withheld on a record the caller may read but not write.
          // The row carries `readOnly` only on a shared panel, so an own panel
          // is unchanged; the server refuses the write either way.
          const editBtn = r.readOnly ? '' : `<button class="btn btn-sm btn-ghost" style="padding:.1rem .4rem;font-size:.7rem;" aria-label="Edit" onclick="event.stopPropagation(); startFactEditById('${r.id}')">${icon('edit')}</button>`;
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
    if (!items.length) return emptyState('Nothing outstanding.', {icon: 'check'});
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
    if (!items.length) return emptyState('Nothing outstanding.', {icon: 'check'});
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
