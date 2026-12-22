// corrections.js - owns the ASR mishear corrections panel: correctionsClientId, lcEsc, correctionsScope, openClientCorrections, openCorrections, closeCorrections, loadCorrections, renderCorrections, addCorrection, editCorrection, deleteCorrection, describeCorrectionPreview, previewCorrections and applyCorrections.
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
        <button class="btn btn-sm" onclick="editCorrection('${lcEsc(r.id)}')" title="Edit" aria-label="Edit">${icon('edit')}</button>
        <button class="btn btn-sm" onclick="deleteCorrection('${lcEsc(r.id)}')" title="Delete" aria-label="Delete">${icon('trash')}</button>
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
