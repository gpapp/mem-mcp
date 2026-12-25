// briefing_actions.js - owns the brief and engagement scope panel UI: resyncBrief, showScopeBrief, toggleScopeItems, _switchScopeTab.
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
      let roster = null;
      try {
        roster = type === 'client'
          ? await api.get('clients/' + id + '/roster')
          : await api.get('contexts/' + id + '/roster');
      } catch(e) { roster = null; }
      // The decision log is the one block that answers "why is this the way it
      // is" rather than "what is outstanding", so it is read alongside the
      // other scope views. Superseded rows are included on purpose: the
      // history is the point.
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
      // decisions taken in them and the records added into one stream, so a
      // sequence is visible without opening several records. It reads scope
      // from the edges server-side, which is why it shares the same
      // clientId/contextId parameters as everything else.
      let timeline = null;
      try {
        timeline = type === 'client'
          ? await api.get('clients/' + id + '/timeline')
          : await api.get('contexts/' + id + '/timeline');
      } catch(e) { timeline = null; }
      // The brief is offered on every panel, including one with no items --
      // an engagement with nothing recorded is exactly when a person wants to
      // read the gap list before walking in.
      const briefHtml = `<div style="padding:.35rem .4rem;border-bottom:1px solid var(--border);">`
        + `<button class="btn btn-sm btn-ghost" style="padding:.15rem .5rem;font-size:.72rem;"`
        + ` onclick="event.stopPropagation(); showScopeBrief('${type}', '${id}')">📋 Brief</button></div>`;
      const rosterRows = (roster && roster.rows) || [];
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
      // The switcher states the counts up front and puts one answer in front of the reader.
      const tabs = [
        { key: 'overview',  label: 'Overview' },
        { key: 'timeline',  label: 'Timeline (' + tlEvents.length + ')' },
        { key: 'decisions', label: 'Decisions (' + decisions.length + ')' },
        { key: 'roster',    label: 'Roster (' + rosterRows.length + ')' },
      ];
      const tabBar = `<div class="scope-tabs" role="tablist">`
        + tabs.map(t => `<button type="button" class="scope-tab" role="tab" data-scope-tab="${t.key}"`
          + ` aria-selected="false" onclick="event.stopPropagation(); _switchScopeTab('${panelKey}', '${t.key}')">${t.label}</button>`).join('')
        + `</div>`;
      const panes = {
        timeline: timelineHtml,
        decisions: decisionsHtml,
        roster: rosterHtml,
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
     height in the client drawer, so stacking several answers made the one a
     reader wanted unreachable without scrolling past the others. */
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
