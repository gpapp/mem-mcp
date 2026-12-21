// status_ui.js - owns the server-status widget and the models panel: modelTitle, statusDotClass, statusWidgetHtml, renderModelsPanel, renderServerStatus, updateEtas, initStatusStream, unloadModel and unloadAllModels.
// expects from core.js: apiBase, api, toast, toastApiError, fmtBytes, fmtEta and the status state (serverStatus, statusSource, statusFallback); escHtml is declared later in the page and only read at runtime.
// load-time rule: this file declares functions only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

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
