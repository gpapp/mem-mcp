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
    // Render inline in the scope panel (above the tabs), not in a modal.
    const statusEl = document.getElementById('scope-brief-status');
    const bodyEl = document.getElementById('scope-brief-body');
    const panel = bodyEl && bodyEl.closest ? bodyEl.closest('.scope-items-panel') : null;
    if (panel) panel.classList.remove('has-brief');
    if (statusEl) statusEl.innerHTML = '';
    if (bodyEl) bodyEl.innerHTML = '<span style="color:var(--muted);font-size:.8rem;">Starting…</span>';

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
      setBriefStatus('error', (err && err.detail) ? err.detail : String(err));
      const body = document.getElementById('scope-brief-body');
      if (body) body.textContent = '⚠️ Could not build the brief: ' + (err && err.detail ? err.detail : err);
    }
  }

  async function toggleScopeItems(panelKey, type, id) {
    const panel = document.getElementById('scope-items-' + panelKey);
    if (!panel) return;
    if (panel.classList.contains('open')) { panel.classList.remove('open'); return; }
    panel.classList.add('open');
    if (panel.dataset.loaded) return;   // already fetched
    panel.classList.remove('has-brief');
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
      // The timeline is the only block that answers "where did this get to?"
      // rather than "where does it stand": it merges the meetings and the
      // records added into one stream, so a sequence is visible without
      // opening several records. It reads scope from the edges server-side.
      let timeline = null;
      try {
        timeline = type === 'client'
          ? await api.get('clients/' + id + '/timeline')
          : await api.get('contexts/' + id + '/timeline');
      } catch(e) { timeline = null; }
      // The brief is offered on every panel, including one with no items --
      // an engagement with nothing recorded is exactly when a person wants to
      // read the gap list before walking in. Result/status render inline above
      // the button (no modal) so the brief stays in context.
      const briefHtml = `<div class="scope-brief-block">`
        + `<div id="scope-brief-inline">`
        +   `<div id="scope-brief-status" class="scope-brief-status"></div>`
        +   `<div id="scope-brief-body" class="scope-brief-body markdown-body"></div>`
        + `</div>`
        + `<button class="btn btn-sm btn-ghost" style="padding:.15rem .5rem;font-size:.72rem;"`
        + ` onclick="event.stopPropagation(); showScopeBrief('${type}', '${id}')">📋 Brief</button></div>`;
      const rosterRows = (roster && roster.rows) || [];
      const tlEvents = (timeline && timeline.events) || [];
      // An empty register is a state with a known remedy, so each one says what
      // to write rather than rendering nothing. A blank tab and a broken tab
      // look identical otherwise, and the reader's only move is to reload.
      const scopeEmpty = (text) => `<p class="scope-empty">${text}</p>`;
      const rosterHtml = rosterRows.length
        ? `<div style="font-size:.76rem;">` + rosterRows.map(p => {
            const name = escHtml(p.name || p.text || 'Unnamed');
            const last = p.lastSeen ? escHtml(String(p.lastSeen).slice(0,10)) : 'never';
            const mentions = (p.mentionCount != null) ? ` · ${p.mentionCount} mention${p.mentionCount === 1 ? '' : 's'}` : '';
            const link = p.id
              ? `<span style="cursor:pointer;text-decoration:underline;text-decoration-style:dotted;" onclick="showFactInMemories('${escHtml(p.id)}')">${name}</span>`
              : name;
            return `<div style="padding:.15rem 0;">&bull; ${link} <span style="color:var(--muted);">· last seen ${last}${mentions}</span></div>`;
          }).join('') + `</div>`
        : scopeEmpty('Nobody is linked to this scope yet. Names mentioned in a diary entry are linked here automatically.');
      // A month group per heading, newest first, undated last.
      const timelineHtml = tlEvents.length
        ? `<div style="font-size:.76rem;">`
          + (timeline.note ? `<div style="color:var(--muted);margin-bottom:.3rem;">${escHtml(timeline.note)}</div>` : '')
          + ((timeline.months) || []).map(g => {
              const rows = (g.events || []).map(ev => {
                const when = String(ev.at || '').slice(0, 10);
                const kind = ev.kind || 'entry';
                const title = escHtml(ev.title || '(untitled)');
                let labelHtml = title;
                if (kind === 'diary' && when) {
                  labelHtml = `<span style="cursor:pointer;text-decoration:underline;text-decoration-style:dotted;" onclick="goToDiaryDate('${escHtml(when)}')">${title}</span>`;
                } else if (kind === 'fact' && ev.id) {
                  labelHtml = `<span style="cursor:pointer;text-decoration:underline;text-decoration-style:dotted;" onclick="showFactInMemories('${escHtml(ev.id)}')">${title}</span>`;
                }
                return `<div style="padding:.1rem 0;">&bull; ${escHtml(when)} &mdash; ${labelHtml} <span style="color:var(--muted);">(${escHtml(kind)})</span></div>`;
              }).join('');
              return `<div style="margin-top:.35rem;"><strong>${escHtml(g.label || 'Undated')}</strong>${rows}</div>`;
            }).join('')
          + `</div>`
        : scopeEmpty('No timeline yet. Every diary entry saved under this scope becomes a line here.');
      // The switcher states the counts up front and puts one answer in front of the reader.
      const tabs = [
        { key: 'overview',  label: 'Overview' },
        { key: 'timeline',  label: 'Timeline (' + tlEvents.length + ')' },
        { key: 'roster',    label: 'Roster (' + rosterRows.length + ')' },
      ];
      const tabBar = `<div class="scope-tabs" role="tablist">`
        + tabs.map(t => `<button type="button" class="scope-tab" role="tab" data-scope-tab="${t.key}"`
          + ` aria-selected="false" onclick="event.stopPropagation(); _switchScopeTab('${panelKey}', '${t.key}')">${t.label}</button>`).join('')
        + `</div>`;
      const panes = {
        timeline: timelineHtml,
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
      panes.overview = (rows.length
        ? rowsHtml
        : scopeEmpty('No items linked yet. Facts and diary entries filed under this scope appear here.'));
      panel.innerHTML = briefHtml + `<div class="scope-tabs-panes">` + tabBar + `<div class="scope-panes">`
        + tabs.map(t => `<div class="scope-pane" data-scope-pane="${t.key}" style="display:none;">${panes[t.key]}</div>`).join('')
        + `</div></div>`;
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
