// diary.js - owns the diary tab: loadDiary and the search/list helpers (onDiarySearch, parseDateQuery, matchesDatePattern, runDiaryVectorSearch, renderDiarySearchResults, diaryEntryTitle, setDiaryListCount, renderDiarySidebar, renderDiarySidebarBatch), the month pager (localDateStr, formatDateDisplay, getDiaryMonthYear, prevMonth, nextMonth, goToToday, onDiaryMonthClick, onDiaryDateClick, renderDiaryMonthPager), the entry view (selectDiaryEntry, renderDiaryEntryView, renderDiaryDeliverables, renderDiaryActions, toggleDiaryAction, renderDiaryMetaDisplay, renderDiaryViewMode, stripDiaryActionSectionsForView), the scope popup and client/project pickers (_showScopePopup, _positionPopup, _stripDuplicateRelevant, _diaryPickClient, _factPickClient, _factPickProject, _relatedCandidates, _factAddRelevant, _factRemoveRelevant, _diaryPickProject, _diaryAddRelevant, _diaryRemoveRelevant), the editor and its link picker (renderDiaryEditMode, renderDiaryMetaEditor, removeDiaryMetaRow, addDiaryMetaRow, getDiaryMetaFromEditor, _busy, saveDiaryEdit, toggleDiaryLinkForm, _DLINK_LIMIT, _dLink, _dlinkState, dlinkCandidates, dlinkSearch, dlinkRender, dlinkPick, dlinkClear, dlinkKeys, dlinkReset, saveDiaryLink, deleteDiaryLink, editEntry, editLastEntry, showDiaryEditor, cancelDiaryEdit, deleteDiaryEntry, editCurrentEntry, saveDiary) and the head of the dedup UI (duplicateClusters, renderDuplicateEmptyState, scanDuplicates, duplicateRecord, renderDuplicateClusters, setDuplicateMaster, toggleDuplicateRecord).
// expects from core.js: api, toast, toastApiError, saveSessionState, memories, diaryEntries, activeDiaryId, diaryMonthYear, diarySearchQuery, clientListCache, MERGE_MAX_CLUSTER, LAZY_BATCH, memPassesScope and the diary list state (diaryVisible, diaryRendered, diaryObserver); renderGraphCategorySidebar and renderMemories come from earlier files, while escHtml and marked are declared later or loaded externally and only read at runtime.
// load-time rule: this file declares functions and its own top-level let/const state only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

  async function loadDiary() {
    try {
      diaryEntries = await api.get('diary');
      if (!diaryMonthYear) {
        diaryMonthYear = null; // reset to current month only if not loaded from state
      }
      document.getElementById('diary-search-input').value = diarySearchQuery;
      _applyDiaryPanelState();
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

  function _diaryPanelSearching() {
    const input = document.getElementById('diary-search-input');
    return !!(input && input.value.trim());
  }

  function _applyDiaryPanelState() {
    const page = document.getElementById('page-diary');
    if (!page) return;
    if (diaryPanelOpen === null) diaryPanelOpen = !_navIsMobile();
    page.classList.toggle('panel-collapsed', !diaryPanelOpen);
    page.classList.toggle('search-active', _diaryPanelSearching());
    const toggle = document.getElementById('diary-panel-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', diaryPanelOpen ? 'true' : 'false');
  }

  function toggleDiaryPanel() {
    if (diaryPanelOpen === null) diaryPanelOpen = !_navIsMobile();
    diaryPanelOpen = !diaryPanelOpen;
    _applyDiaryPanelState();
  }

  function onDiarySearch(q) {
    clearTimeout(diarySearchTimer);
    diarySearchQuery = q.trim();
    _applyDiaryPanelState();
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
      el.innerHTML = emptyState('No entries.', {icon: 'diary'});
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

  // The mirror image of the Actions tab's source column: the commitments this
  // entry raised, read by sourceId off the RAISED_IN edge. Fetched after the
  // paint because the register is a different node type — carrying it inline
  // on every diary list row would be a join in the renderer. Every status is
  // shown, because "what did this meeting raise" is a closed question: an item
  // the meeting produced does not stop being raised by it when it is done.
  // ---------------------------------------------------------------------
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
      if (a.overdue) meta.push('<span style="color:var(--danger);">overdue</span>');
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
        ${dro ? '' : `<button class="link-action-btn" onclick="deleteDiaryLink('${entry.id}', '${m.id}')" aria-label="Delete" name="Delete">${icon('trash')}</button>`}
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
          <button class="item-menu-btn" onclick="_showDiaryMenu(this, '${entry.id}')" aria-label="Actions">${icon('menu')}</button>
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
        ${dro ? '' : `<button class="link-action-btn" onclick="deleteDiaryLink('${entry.id}', '${m.id}', true)" aria-label="Delete" name="Delete">${icon('trash')}</button>`}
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
        <div style="font-size:.75rem;font-weight:700;text-transform:uppercase;color:var(--muted);letter-spacing:.5px;margin-bottom:.5rem;">${icon('edit')} Editing Entry</div>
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
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>
          </tr>`).join('')}
          <tr data-key="">
            <td style="padding:2px 4px;"><input class="de-meta-key" placeholder="new key" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><input class="de-meta-val" placeholder="value" style="width:100%; border:1px solid var(--border); border-radius:3px; padding:2px 4px;"></td>
            <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>
          </tr>
        </tbody>
      </table>
      <button class="btn btn-ghost btn-sm" onclick="addDiaryMetaRow()">${icon('plus')} Add Row</button>`;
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
      <td style="padding:2px 4px;"><button class="btn btn-danger btn-sm" onclick="removeDiaryMetaRow(this)" aria-label="Delete" name="Delete">${icon('trash')}</button></td>`;    tbody.appendChild(tr);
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
