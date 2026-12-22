// corrections.js - owns the ASR mishear corrections panel on both surfaces: the body-level overlay (correctionsClientId, openClientCorrections, openCorrections, closeCorrections) and the inline panel in the client detail (renderClientCorrections, loadInlineCorrections). The logic is shared and parameterised by surface: _corrEl, _corrClient, lcEsc, correctionsScope, _loadCorrectionsOn, _renderCorrectionsOn, _addCorrectionOn, _editCorrectionOn, _deleteCorrectionOn, describeCorrectionPreview, _previewCorrectionsOn, _applyCorrectionsOn, plus the overlay entry points loadCorrections, renderCorrections, addCorrection, editCorrection, deleteCorrection, previewCorrections, applyCorrections and the inline ones addInlineCorrection, editInlineCorrection, deleteInlineCorrection, previewInlineCorrections, applyInlineCorrections.
// expects from core.js: api, toast, toastApiError, clientListCache, liveDetail; nothing here is read before core.js init() runs, so the order only matters for the inline handlers that call it later.
// load-time rule: this file declares functions and one top-level let state only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

  // ASR mishear corrections, scoped to the client selected on the recording.
  //
  // The same dictionary is applied automatically on every diary save for that
  // client (the inbound path a processed transcription takes), so this panel
  // has two jobs: maintain the list, and sweep what was stored before a rule
  // existed. Preview is a real dry run -- it counts and writes nothing -- which
  // is why Apply is disabled until a preview says there is something to change.
  // ---------------------------------------------------------------------
  let correctionsClientId = null;

  // One dictionary, two surfaces: the body-level overlay (Live toolbar and the
  // client menu) and the inline panel in the client detail. The operations
  // below are written once and parameterised by surface; only the element ids
  // differ, and _corrEl is the one place that knows both sets. The markup is
  // not shared: each surface owns its own.
  function _corrEl(surface, kind) {
    return document.getElementById(
      (surface === 'inline' ? 'client-corrections-' : 'corrections-') + kind);
  }

  function _corrClient(surface) {
    if (surface !== 'inline') return correctionsClientId;
    const body = _corrEl('inline', 'body');
    return (body && body.dataset.clientId) || '';
  }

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

  // The inline panel in the client detail. The overlay still exists for the
  // Live toolbar, where there is no client detail to mount a panel in; this is
  // the same dictionary, mounted in the page.
  function renderClientCorrections(c) {
    return `<div class="lc-note">Every save for ${lcEsc(c.name)} is corrected automatically. Preview counts before Apply rewrites stored records.</div>
      <div class="lc-add">
        <input id="client-corrections-wrong" placeholder="heard as (Deutche Bank)">
        <input id="client-corrections-right" placeholder="should be (Deutsche Bank)">
        <button class="btn btn-sm btn-primary" onclick="addInlineCorrection()">Add</button>
      </div>
      <div id="client-corrections-list" class="lc-list"></div>
      <div class="lc-actions">
        <button class="btn btn-sm" onclick="previewInlineCorrections()">Preview changes</button>
        <button class="btn btn-sm" id="client-corrections-apply"
                onclick="applyInlineCorrections()" disabled>Apply to existing records</button>
      </div>
      <div id="client-corrections-preview" class="lc-preview" hidden></div>`;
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

  async function loadCorrections() { return _loadCorrectionsOn('overlay'); }
  async function loadInlineCorrections() { return _loadCorrectionsOn('inline'); }

  async function _loadCorrectionsOn(surface) {
    const clientId = _corrClient(surface);
    if (!clientId) return;
    try {
      const data = await api.get('live/corrections', { clientId: clientId });
      _renderCorrectionsOn(surface, data.corrections || []);
    } catch (e) {
      toastApiError(e, 'Could not load the corrections.');
    }
  }

  function renderCorrections(rules) { _renderCorrectionsOn('overlay', rules); }

  function _renderCorrectionsOn(surface, rules) {
    const list = _corrEl(surface, 'list');
    if (!list) return;
    if (!rules.length) {
      list.innerHTML = '<div class="lc-note">No corrections yet for this client. Add one above — "Deutche Bank" in the left field, "Deutsche Bank" in the right.</div>';
      return;
    }
    const edit = surface === 'inline' ? 'editInlineCorrection' : 'editCorrection';
    const remove = surface === 'inline' ? 'deleteInlineCorrection' : 'deleteCorrection';
    list.innerHTML = rules.map(r => `
      <div class="lc-row" data-id="${lcEsc(r.id)}">
        <span class="lc-wrong">${lcEsc(r.wrong)}</span>
        <span class="lc-arrow">→</span>
        <span class="lc-right">${lcEsc(r.right)}</span>
        <span class="lc-spacer"></span>
        <button class="btn btn-sm" onclick="${edit}('${lcEsc(r.id)}')" title="Edit" aria-label="Edit">${icon('edit')}</button>
        <button class="btn btn-sm" onclick="${remove}('${lcEsc(r.id)}')" title="Delete" aria-label="Delete">${icon('trash')}</button>
      </div>`).join('');
  }

  async function addCorrection() { return _addCorrectionOn('overlay'); }
  async function addInlineCorrection() { return _addCorrectionOn('inline'); }

  async function _addCorrectionOn(surface) {
    const wrongEl = _corrEl(surface, 'wrong');
    const rightEl = _corrEl(surface, 'right');
    const wrong = ((wrongEl && wrongEl.value) || '').trim();
    const right = ((rightEl && rightEl.value) || '').trim();
    if (!wrong || !right) {
      toast('Both sides of a correction are required.', 3000);
      return;
    }
    try {
      await api.post('live/corrections', { clientId: _corrClient(surface), wrong, right });
      if (wrongEl) wrongEl.value = '';
      if (rightEl) rightEl.value = '';
      await _loadCorrectionsOn(surface);
    } catch (e) {
      toastApiError(e, 'Could not add the correction.');
    }
  }

  async function editCorrection(id) { return _editCorrectionOn('overlay', id); }
  async function editInlineCorrection(id) { return _editCorrectionOn('inline', id); }

  async function _editCorrectionOn(surface, id) {
    const list = _corrEl(surface, 'list');
    const row = list ? list.querySelector(`.lc-row[data-id="${id}"]`) : null;
    if (!row) return;
    const wrong = prompt('Heard as:', row.querySelector('.lc-wrong').textContent);
    if (wrong === null) return;
    const right = prompt('Should be:', row.querySelector('.lc-right').textContent);
    if (right === null) return;
    try {
      await api.patch('live/corrections/' + encodeURIComponent(id), { wrong, right });
      await _loadCorrectionsOn(surface);
    } catch (e) {
      toastApiError(e, 'Could not change the correction.');
    }
  }

  async function deleteCorrection(id) { return _deleteCorrectionOn('overlay', id); }
  async function deleteInlineCorrection(id) { return _deleteCorrectionOn('inline', id); }

  async function _deleteCorrectionOn(surface, id) {
    if (!confirm('Delete this correction? Text already rewritten stays as it is.')) return;
    try {
      await api.delete('live/corrections/' + encodeURIComponent(id));
      await _loadCorrectionsOn(surface);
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

  async function previewCorrections() { return _previewCorrectionsOn('overlay'); }

  async function previewInlineCorrections() { return _previewCorrectionsOn('inline'); }

  async function _previewCorrectionsOn(surface) {
    const box = _corrEl(surface, 'preview');
    const apply = _corrEl(surface, 'apply');
    if (!box || !apply) return;
    box.hidden = false;
    box.textContent = 'Counting…';
    apply.disabled = true;
    try {
      const r = await api.post('live/corrections/preview', { clientId: _corrClient(surface) });
      const facts = r.facts || { changed: 0 };
      box.textContent = describeCorrectionPreview(r);
      apply.disabled = (r.segments.changed + r.entries.changed + (facts.changed || 0)) === 0;
    } catch (e) {
      box.textContent = 'Could not preview: ' + (e.detail || e.message || e);
    }
  }

  async function applyCorrections() { return _applyCorrectionsOn('overlay'); }

  async function applyInlineCorrections() { return _applyCorrectionsOn('inline'); }

  async function _applyCorrectionsOn(surface) {
    const box = _corrEl(surface, 'preview');
    const apply = _corrEl(surface, 'apply');
    if (!box || !apply) return;
    apply.disabled = true;
    box.hidden = false;
    box.textContent = 'Applying…';
    try {
      const r = await api.post('live/corrections/apply', { clientId: _corrClient(surface) });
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
