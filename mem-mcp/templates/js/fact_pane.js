// fact_pane.js - owns the memories list and fact detail pane: loadMemories and the category/graph/alphabet sidebars (renderCategorySidebar, toggleGraphCategory, clearGraphCategoryFilter, renderGraphCategorySidebar, setCategory, renderAlphabetFilter, setLetterFilter), the list (renderMemories, renderMemoriesBatch, renderMemoryListItem), the pane (selectFact, clearFactPane, renderFactPane, renderMetaDisplay, renderMetaEditor, removeMetaRow, addMetaRow, getMetaFromEditor, renderLinkSection, startFactEdit), the fact and diary item menus (_showFactMenu, _factMenuEdit/Graph/Map/CopyMd/Delete/Dedup/Reload/Reclassify, _showDiaryMenu, _diaryMenuEdit/CopyMd/Graph/Delete/Reload/Reclassify), the extract-participants modal (_closePeopleModal, _diaryMenuExtractPeople, _confirmPeopleLink), edits (saveFactEdit, saveEdit, addMemory, deleteMemory), the link operations (showLinkEdit, saveLinkEdit, deleteLink, deleteDiaryLinkFromFact, cancelLinkEdit, copyToClipboard, copyFactMd, copyDiaryMd), the pane-link picker (togglePaneLinkForm, _paneLinkState, _paneLinkTitle, _paneLinkBody, _paneLinkDiaryHaystack, _paneLinkSortKey, paneLinkCandidates, paneLinkSearch, paneLinkRender, paneLinkPick, paneLinkClear, paneLinkKeys, savePaneLink) and the graph helpers in this section (jumpToMemory, graphLeftFocusOffset, openInGraph, hideGraphItemPanel, openGraphPanelRecord, showGraphItemPanel), plus the _FACT_MENU_WRITERS/_DIARY_MENU_WRITERS consts and the _factMenuId/_diaryMenuId/_PANE_LINK_LIMIT/_paneLink/_graphPanelToken/_graphPanelRecord/_diaryEntriesPromise state.
// expects from core.js: api, toast, toastApiError, switchTab, saveSessionState, memories, diaryEntries, activeDiaryId, selectedFactId, activeCategory, activeLetterFilter, activeGraphCategories, graphLoaded, isBuildMode, memVisible, memRendered, memObserver, LAZY_BATCH, network, graphData, graphRawLabelById, clientListCache, memPassesScope, mdBarHtml, mdPreviewHtml, mdEditorWire, marked and the Jinja consts; escHtml, diaryEntryTitle, showItemMenu, renderDiaryEditMode, addToBuildGraph, deleteDiaryEntry, showOnMap, openFactDedup, loadGraph, renderDiaryEntryView, renderDiarySidebar and renderDiaryMonthPager are declared later and only read at runtime.
// load-time rule: this file declares functions and its own top-level let/const state only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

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
        selectFact(selectedFactId, {history:false});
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

  function _applyMemoriesPanelState() {
    const page = document.getElementById('page-memories');
    if (!page) return;
    if (memoriesPanelOpen === null) memoriesPanelOpen = !_navIsMobile();
    page.classList.toggle('panel-collapsed', !memoriesPanelOpen);
    const toggle = document.getElementById('memories-panel-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', memoriesPanelOpen ? 'true' : 'false');
  }

  function toggleMemoriesPanel() {
    if (memoriesPanelOpen === null) memoriesPanelOpen = !_navIsMobile();
    memoriesPanelOpen = !memoriesPanelOpen;
    _applyMemoriesPanelState();
  }

  function renderMemories() {
    const el = document.getElementById('memories-list');
    const query = document.getElementById('search-query').value.toLowerCase();
    const sort = document.getElementById('sort-order').value;
    lastSearchQuery = query;
    lastSortOrder = sort;
    _applyMemoriesPanelState();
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

    if (!filtered.length) { el.innerHTML = emptyState('No matching memories.', {icon: 'search'}); return; }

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

  function selectFact(id, opts) {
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
    if (!(opts && opts.history === false)) pushViewHistory();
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
            <button class="btn btn-ghost btn-sm" onclick="clearFactPane()">${icon('close')} Close</button>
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
      const addRelevant = ro ? '' : '<button class="scope-chip scope-chip--add" onclick="_factAddRelevant(this,' + q(m.id) + ')" title="Add related client or project">' + icon('plus') + '</button>';
      const actionsMenu = ro ? '' : '<button class="item-menu-btn" title="Actions" onclick="_showFactMenu(this)">' + icon('menu') + '</button>';
      const linkActions = ro ? '' : '<div class="fact-detail-actions"><button class="btn btn-ghost btn-sm" onclick="togglePaneLinkForm(' + q(m.id) + ')">' + icon('share') + ' Link</button></div>';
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
              <button class="btn btn-ghost btn-sm" onclick="clearFactPane()" style="flex-shrink:0;" aria-label="Close" name="Close">${icon('close')}</button>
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
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>
          </tr>`).join('')}
          <tr data-key="">
            <td style="padding:2px 4px;"><input class="meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>
          </tr>
        </tbody>
      </table>
      <button class="btn btn-ghost btn-sm" onclick="addMetaRow()">${icon('plus')} Add Row</button>`;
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
      <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>`;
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
          const glyph = isIncoming ? (isFact(l) ? '🔗' : '📝') : '🔗';
          const label = isIncoming
            ? `${glyph} ${displayName} ← ${displayRel}`
            : `${glyph} ${displayRel} → ${displayName}`;
          // Plain strings, not nested template literals -- see renderFactPane.
          const q = (s) => "'" + String(s).replace(/'/g, "\\'") + "'";

          if (!isFact(l)) {
            return `<span class="link-badge" id="link-badge-${m.id}-${l.target_id}">
              <span class="link-content" style="cursor:pointer;" data-nav-kind="diary" data-nav-id="${l.target_id}">${label}</span>
              ${ro ? '' : '<button class="link-action-btn" onclick="deleteDiaryLinkFromFact(' + q(l.target_id) + ', ' + q(m.id) + ')" aria-label="Delete" name="Delete">' + icon('trash') + '</button>'}
            </span>`;
          }

          const apiSource = isIncoming ? l.target_id : m.id;
          const apiTarget = isIncoming ? m.id : l.target_id;
          return `<span class="link-badge" id="link-badge-${m.id}-${l.target_id}">
            <span class="link-content" data-nav-kind="fact" data-nav-id="${l.target_id}" style="cursor:pointer;">${label}</span>
            ${ro ? '' : '<button class="link-action-btn" onclick="showLinkEdit(' + q(m.id) + ',' + q(l.target_id) + ',' + q(displayRel) + ',' + q(displayName) + ',' + q(apiSource) + ',' + q(apiTarget) + ')" aria-label="Edit link" name="Edit">' + icon('edit') + '</button>'
              + '<button class="link-action-btn" onclick="deleteLink(' + q(apiSource) + ',' + q(apiTarget) + ',' + q(l.rel) + ')" aria-label="Delete link" name="Delete">' + icon('trash') + '</button>'}
          </span>`;
        }).join('')}
      </div>
    </div>`;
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
        <button type="submit" name="Save" aria-label="Save" style="color: var(--success);">${icon('check')}</button>
        <button type="button" onclick="deleteLink('${apiSource}', '${apiTarget}', '${escHtml(relType)}')" name="Delete" aria-label="Delete" style="color: var(--danger);">${icon('trash')}</button>
        <button type="button" onclick="cancelLinkEdit('${badgeSource}', '${badgeTarget}', '${escHtml(relType)}', '${escHtml(targetLabel)}', '${apiSource}', '${apiTarget}')" name="Cancel" aria-label="Cancel" style="color: var(--muted);">${icon('close')}</button>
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
      <button class="link-action-btn" onclick="showLinkEdit('${badgeSource}', '${badgeTarget}', '${escHtml(relType)}', '${escHtml(targetLabel)}', '${apiSource}', '${apiTarget}')" name="Edit link" aria-label="Edit link">${icon('edit')}</button>
      <button class="link-action-btn" onclick="deleteLink('${apiSource}', '${apiTarget}', '${escHtml(relType)}')" name="Delete link" aria-label="Delete link">${icon('trash')}</button>
    `;
  }

  let _jumpSelectTimer = null;
  function cancelPendingJump() {
    if (_jumpSelectTimer !== null) {
      clearTimeout(_jumpSelectTimer);
      _jumpSelectTimer = null;
    }
  }

  function jumpToMemory(targetId) {
    cancelPendingJump();
    _muteHistory(() => {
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
    });
    selectedFactId = targetId;
    pushViewHistory();
    _jumpSelectTimer = setTimeout(() => {
      _jumpSelectTimer = null;
      selectFact(targetId, {history:false});
    }, 100);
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
    if (r.isDiary) { _muteHistory(() => { switchTab('diary'); selectDiaryEntry(r.id); }); pushViewHistory(); }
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
      + '<button class="btn btn-ghost btn-sm" onclick="hideGraphItemPanel()" title="Close panel" aria-label="Close panel">' + icon('close') + '</button></div>';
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
