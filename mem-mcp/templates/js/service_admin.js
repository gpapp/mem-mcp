// service_admin.js - owns the service and admin UI: loadServiceData/loadDataPanel/switchServiceTab, the users panel (loadUsers, fetchUsers, renderSignupState, renderUsers, disableUser, enableUser, deleteUser), consistency (runConsistency, renderConsistency, runRepair), loadWhoami, loadAudit, reclassify (startReclassify, renderReclassify, loadReclassifyStatus, pollReclassify) and access keys/savepoints/backup (fetchPSKs through applyBackupCompletion), plus the savepoints/users/backup in-flight state.
// expects from core.js: api, toast, toastApiError, SERVICE_TABS, serviceTab, activeTab, switchTab, memories, clientListCache, clientActiveMap, graphLoaded, saveSessionState, logout and the Jinja consts MCP_URL/SESSION_MAX_AGE_DAYS; escHtml is declared later in the page and only read at runtime.
// load-time rule: this file declares functions and its own top-level let state only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

  async function loadServiceData() {
    // Entering the tab primes only the panel the admin is actually looking at.
    // Backup (`loadSavepoints` reads the Qdrant snapshot list) and Maintenance
    // (reclassify status reads the job) are the expensive ones, so priming all
    // of them on every entry would do work whose result is thrown away the
    // moment they switch away from it. The models fetch is one snapshot the SSE
    // stream is already pushing to every signed-in user, so it costs nothing
    // extra. Audit stays manual: its panel has the Refresh button.
    const panel = serviceTab || 'users';
    if (panel === 'users') loadUsers();
    if (panel === 'backup') loadSavepoints();
    if (panel === 'maintenance') loadDataPanel();
    if (panel === 'models') api.get('status').then(renderServerStatus).catch(() => {});
  }

  function loadDataPanel() {
    // The Maintenance panel: the reclassify job's current state and the dedup
    // panel's first render. Savepoints moved to the Backup panel, which primes
    // them itself.
    loadReclassifyStatus();
    if (!duplicateClusters.length) renderDuplicateEmptyState();
  }

  function switchServiceTab(tab) {
    // Guarded, not trusted: this is also reached from a persisted value, and a
    // name matching no panel would clear every panel's `active` class and leave
    // the Service tab blank with no error anywhere.
    if (SERVICE_TABS.indexOf(tab) === -1) {
      console.warn('Unknown service sub-tab "' + tab + '"; falling back to users');
      tab = 'users';
    }
    serviceTab = tab;
    document.querySelectorAll('.service-panel').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('#page-service .mode-toggle button').forEach(b => b.classList.remove('active'));
    const panel = document.getElementById('service-' + tab);
    if (panel) panel.classList.add('active');
    const btn = document.getElementById('svc-tab-' + tab);
    if (btn) btn.classList.add('active');
    if (activeTab === 'service') loadServiceData();
    saveSessionState();
    pushViewHistory();
  }

  // ---------------------------------------------------------------- Users ---

  async function loadUsers(opts) {
    const force = !!(opts && opts.force);
    if (usersInFlight) return usersInFlight;
    if (usersLoaded && !force) return Promise.resolve();
    usersInFlight = fetchUsers().finally(() => { usersInFlight = null; });
    return usersInFlight;
  }

  async function fetchUsers() {
    const box = document.getElementById('users-table');
    try {
      const data = await api.get('admin/users');
      usersLoaded = true;
      renderSignupState(data.registration || {});
      renderUsers(data.users || [], data);
    } catch (e) {
      usersLoaded = false;
      if (box) box.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">⚠️ Could not load users${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function renderSignupState(cfg) {
    const el = document.getElementById('signup-state');
    if (!el) return;
    // Read-only on purpose. MEM_REGISTRATION_ENABLED is read once at import, so
    // a toggle here would need a second store of its own and would eventually
    // disagree with the env var the landing page actually renders from.
    const email = cfg.email ? '✅ on' : '⏸️ off';
    const google = cfg.google ? '✅ on' : '⏸️ off';
    el.innerHTML = `<strong>Signup:</strong> email/password ${email} · Google ${google}. `
      + 'Signups are turned on with <code>MEM_REGISTRATION_ENABLED=1</code> in the environment '
      + 'and changing it needs a restart. Minimum password length is '
      + `${cfg.password_hint || '?'} characters.`;
  }

  function renderUsers(users, data) {
    const box = document.getElementById('users-table');
    if (!box) return;
    if (!users.length) {
      box.innerHTML = '<div class="srv-empty">No accounts found.</div>';
      return;
    }
    const rows = users.map(u => {
      const tags = (u.sources || []).map(s => `<span class="tag-badge">${escHtml(s)}</span>`).join('');
      const state = u.is_admin
        ? '<span class="tag-badge">admin</span>'
        : (u.disabled ? '<span class="mtag srv-warn">disabled</span>' : '<span class="mtag">active</span>');
      const verified = u.verified ? '' : ' <span class="mtag srv-warn">unverified</span>';
      // Three different half-worked operations, so three different affordances
      // rather than one boolean. can_manage gates Disable/Enable (a Google-only
      // vault has no credentials row, so it has no disabled_at to set and the
      // route would 404), can_delete gates Delete, and manage_note says which
      // of the two reasons applies -- an operator looking at a row with no
      // buttons is owed the reason, not just the absence.
      const suspend = u.can_manage
        ? (u.disabled
            ? `<button class="btn btn-sm" onclick="enableUser('${escHtml(u.user_id)}')">✅ Enable</button>`
            : `<button class="btn btn-sm" onclick="disableUser('${escHtml(u.user_id)}')">⏸️ Disable</button>`)
        : `<span style="font-size:.78rem; color:var(--muted);">${escHtml(u.manage_note || 'not suspendable')}</span>`;
      const remove = u.can_delete
        ? ` <button class="btn btn-sm btn-danger" onclick="deleteUser('${escHtml(u.user_id)}')">${icon('trash')} Delete</button>`
        : '';
      const actions = suspend + remove;
      return `<tr>
        <td style="font-weight:600;">${escHtml(u.user_id)} ${state}${verified}</td>
        <td>${tags}</td>
        <td>${escHtml(u.email || '—')}</td>
        <td style="white-space:nowrap;">${u.created_at ? escHtml(humanStamp(new Date(u.created_at * 1000).toISOString())) : '—'}</td>
        <td style="text-align:right;">${actions}</td>
      </tr>`;
    }).join('');
    const ht = (data && data.htpasswd_path)
      ? `<p style="font-size:.8rem; color:var(--muted); margin-top:.75rem;">Accounts found in <code>${escHtml(data.htpasswd_path)}</code> are listed but not editable — the app cannot write that file.</p>`
      : '';
    box.innerHTML = `<table style="width:100%; border-collapse:collapse; font-size:.85rem;">
        <thead><tr style="text-align:left; border-bottom:1px solid var(--border);">
          <th style="padding:.4rem .5rem;">Account</th>
          <th style="padding:.4rem .5rem;">Sources</th>
          <th style="padding:.4rem .5rem;">Email</th>
          <th style="padding:.4rem .5rem;">Created</th>
          <th style="padding:.4rem .5rem;"></th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>` + ht;
  }

  async function disableUser(name) {
    if (!confirm(`Disable ${name}?\n\nThey will not be able to sign in or use their access keys. Their vault stays exactly where it is, and Enable puts it back.`)) return;
    try {
      await api.post(`admin/users/${encodeURIComponent(name)}/disable`, {});
      toast(`⏸️ ${name} disabled`, 3000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not disable ${name}`); }
  }

  async function enableUser(name) {
    try {
      await api.post(`admin/users/${encodeURIComponent(name)}/enable`, {});
      toast(`✅ ${name} enabled`, 3000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not enable ${name}`); }
  }

  async function deleteUser(name) {
    // Two confirmations, because this is the one irreversible button in the
    // app: the account goes, every credential goes with it, and nothing comes
    // back. The second names what is deliberately NOT removed, since "delete"
    // on an account holding a vault is otherwise a fair thing to read as
    // "delete the vault too".
    if (!confirm(`Delete ${name} FOREVER?\n\nThis removes their account, their Google link, every access key and every browser session.\n\nIt cannot be undone.`)) return;
    if (!confirm(`Last confirmation: delete ${name}? Their records stay in the vault, but the account will not exist afterwards.`)) return;
    try {
      const res = await api.delete(`admin/users/${encodeURIComponent(name)}`);
      const r = res.removed || {};
      const what = [];
      if (r.credentials) what.push('account');
      if (r.access_keys) what.push(r.access_keys + ' key(s)');
      if (r.sessions) what.push(r.sessions + ' session(s)');
      toast(`🗑️ ${name} deleted${what.length ? ' — ' + what.join(', ') : ''}`, 6000);
      loadUsers({ force: true });
    } catch (e) { toastApiError(e, `Could not delete ${name}`); }
  }

  // ---------------------------------------------------------- Consistency ---

  async function runConsistency() {
    const btn = document.getElementById('consistency-btn');
    const status = document.getElementById('consistency-status');
    if (btn) btn.disabled = true;
    if (status) status.textContent = 'Checking the graph against the vector index…';
    try {
      renderConsistency(await api.get('admin/consistency'));
    } catch (e) {
      if (status) status.textContent = '';
      toastApiError(e, 'The consistency check failed');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderConsistency(res) {
    const status = document.getElementById('consistency-status');
    const box = document.getElementById('consistency-issues');
    if (!status || !box) return;
    const all = [].concat((res.facts || {}).issues || [], (res.diary || {}).issues || []);
    const skipped = (res.facts || {}).skipped || (res.diary || {}).skipped;
    if (!all.length) {
      // A skipped run is not a clean run. Saying "the stores agree" after a
      // check that never reached the database is the one answer here that
      // would be a lie, so the skip is named instead.
      status.textContent = skipped
        ? 'The database was unavailable — nothing was checked.'
        : '✅ The graph and the vector index agree.';
      box.innerHTML = '';
      return;
    }
    status.textContent = `⚠️ ${all.length} discrepancy(ies) found. Repair fixes the ones that have an automatic fix.`;
    box.innerHTML = all.map(i =>
      '<div style="display:flex; gap:.6rem; align-items:baseline; padding:.45rem .6rem; margin-bottom:.3rem; border:1px solid var(--border); border-radius:6px; font-size:.82rem;">'
      + `<span class="mtag" style="white-space:nowrap;">${escHtml(i.kind || 'issue')}</span>`
      + `<span>${i.user ? `<strong>${escHtml(i.user)}</strong> — ` : ''}${escHtml(i.detail || '')}</span>`
      + '</div>').join('');
  }

  async function runRepair() {
    const btn = document.getElementById('repair-btn');
    const status = document.getElementById('consistency-status');
    if (!confirm('Repair the vault?\n\nThis re-embeds records that have no vector, deletes vector points with no record behind them, fills in missing diary titles and timestamps, and prunes links that cross between vaults.\n\nRun the check first if you have not — this is the expensive one.')) return;
    if (btn) btn.disabled = true;
    if (status) status.textContent = 'Repairing…';
    try {
      const res = await api.post('admin/repair', {});
      const o = res.orphans || {}, d = res.diary || {};
      status.textContent = '✅ Repair complete — '
        + `${o.deleted || 0} orphan point(s) deleted, `
        + `${o.reembedded || 0} record(s) re-embedded, `
        + `${o.pruned_links || 0} dangling link(s) pruned, `
        + `${d.titled || 0} diary title(s) filled in, `
        + `${d.dated || 0} timestamp(s) filled in.`;
      toast('🔧 Repair complete', 5000);
      if (o.deleted || o.reembedded) {
        // The repair wrote vectors and deleted points, so anything cached from
        // before it may now be wrong. Same reason a restore clears everything.
        memories = []; diaryEntries = []; clientListCache = []; clientActiveMap = {}; graphLoaded = false;
        await Promise.allSettled([loadMemories(), loadClients(), loadDiary()]);
      }
    } catch (e) {
      if (status) status.textContent = '';
      toastApiError(e, 'The repair failed');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadWhoami() {
    try { const info = await api.get('whoami'); document.getElementById('user-badge').textContent = '👤 ' + info.user; } catch(_) {}
  }

  async function loadAudit() {
    const el = document.getElementById('audit-log');
    if (!el) return;
    try {
      const r = await api.get('audit?limit=100');
      const rows = (r && r.audit) ? r.audit : (Array.isArray(r) ? r : []);
      if (!rows.length) { el.innerHTML = '<p class="empty">No audit entries.</p>'; return; }
      el.innerHTML = rows.map(x => `<div>${escHtml(x.ts||'')} · ${escHtml(x.actor_user_id||'')} · ${escHtml(x.action||'')} · ${escHtml(x.target_type||'')}:${escHtml(x.target_id||'')} ${x.shared?'(shared)':''}</div>`).join('');
    } catch(e) { el.innerHTML = '<p class="empty">⚠️ Could not load.</p>'; }
  }

  let reclassifyTimer = null;

  async function startReclassify() {
    if (!confirm('Reclassify ALL memories and diary entries? Existing client assignments will be replaced. This runs in the background.')) return;
    const btn = document.getElementById('reclassify-btn');
    try {
      const job = await api.post('maintenance/reclassify', {});
      if (btn) btn.disabled = true;
      renderReclassify(job);
      pollReclassify();
    } catch(e) {
      if (e && e.status === 409) { toastApiError(e, 'Reclassification already running'); pollReclassify(); }
      else toast('⚠️ Could not start reclassification');
    }
  }

  function renderReclassify(job) {
    const el = document.getElementById('reclassify-status');
    const track = document.getElementById('reclassify-track');
    const bar = document.getElementById('reclassify-bar');
    const btn = document.getElementById('reclassify-btn');
    if (!el) return;
    if (!job || job.state === 'idle') {
      el.textContent = '';
      if (track) track.style.display = 'none';
      return;
    }
    const pct = job.total ? Math.round(100 * job.done / job.total) : 0;
    if (track) track.style.display = job.state === 'running' ? 'block' : 'none';
    if (bar) bar.style.width = pct + '%';
    if (job.state === 'running') {
      el.textContent = `🔄 Classifying… ${job.done}/${job.total} (${job.linked} linked)`;
    } else if (job.state === 'done') {
      // `total` only counts what was classified, so without the manual count
      // a vault where most entries have a chosen client reads as if the run
      // ignored them.
      const kept = job.manual_skipped ? ` ${job.manual_skipped} left on their set client/project.` : '';
      el.textContent = `✅ Done — ${job.linked}/${job.total} linked, ${job.unlinked} generic.${kept}`;
      if (btn) btn.disabled = false;
    } else if (job.state === 'error') {
      el.textContent = `⚠️ Failed: ${job.error || 'unknown error'}`;
      if (btn) btn.disabled = false;
    }
  }

  async function loadReclassifyStatus() {
    try {
      const job = await api.get('maintenance/reclassify');
      renderReclassify(job);
      if (job && job.state === 'running') pollReclassify();
    } catch(_) {}
  }

  async function pollReclassify() {
    if (reclassifyTimer) { clearInterval(reclassifyTimer); reclassifyTimer = null; }
    let running = true;
    const tick = async () => {
      try {
        const job = await api.get('maintenance/reclassify');
        renderReclassify(job);
        running = !!job && job.state === 'running';
      } catch(_) { running = false; }
      if (!running && reclassifyTimer) { clearInterval(reclassifyTimer); reclassifyTimer = null; }
    };
    await tick();
    if (running && !reclassifyTimer) reclassifyTimer = setInterval(tick, 2000);
  }

  let psksLoaded = false;
  let psksInFlight = null;
  let psksCache = [];

  async function fetchPSKs() {
    const list = document.getElementById('psk-list');
    try {
      const data = await api.get('psks');
      psksLoaded = true;
      renderPSKs(data.psks || []);
      renderSessions(data.sessions || []);
    } catch (e) {
      psksLoaded = false;
      if (list) list.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">\u26a0\ufe0f Could not load access keys${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function loadPSKs(opts) {
    const force = !!(opts && opts.force);
    if (psksInFlight) return psksInFlight;
    if (psksLoaded && !force) return Promise.resolve();
    psksInFlight = fetchPSKs().finally(() => { psksInFlight = null; });
    return psksInFlight;
  }

  function refreshPSKs() { return loadPSKs({ force: true }); }

  function fmtWhen(ts) {
    if (!ts) return 'never';
    const then = new Date(ts * 1000);
    if (Number.isNaN(then.getTime())) return 'never';
    const secs = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (secs < 90) return 'just now';
    if (secs < 5400) return Math.floor(secs / 60) + ' min ago';
    if (secs < 172800) return Math.floor(secs / 3600) + ' h ago';
    return then.toLocaleDateString();
  }

  function fmtDay(ts) {
    if (!ts) return '';
    const then = new Date(ts * 1000);
    return Number.isNaN(then.getTime()) ? '' : then.toLocaleDateString();
  }

  function renderPSKs(rows) {
    const el = document.getElementById('psk-list');
    if (!el) return;
    psksCache = rows;
    if (!rows.length) {
      el.innerHTML = '<div style="font-size:.9rem; color:var(--muted);">No access keys yet. Create one above, then paste it into the connection command.</div>';
      return;
    }
    el.innerHTML = rows.map(row => {
      const dead = row.status !== 'active';
      const label = row.label ? escHtml(row.label) : '<em style="color:var(--muted)">unlabelled</em>';
      const badge = dead
        ? '<span style="color:var(--muted)">' + escHtml(row.status) + '</span>'
        : '<span style="color:var(--success)">active</span>';
      const expiry = row.expires_at ? ' \u00b7 expires ' + fmtDay(row.expires_at) : '';
      const action = dead ? '' :
        '<button class="btn btn-sm" onclick="revokePSK(\'' + escHtml(row.id) + '\')">\ud83d\uddd1\ufe0f Revoke</button>';
      return '<div style="display:flex; gap:.75rem; align-items:center; padding:.5rem 0; border-bottom:1px solid var(--border);">' +
          '<div style="flex:1; min-width:0;">' +
            '<div><strong>' + label + '</strong> <code>' + escHtml(row.prefix) + '\u2026</code> ' + badge + '</div>' +
            '<div style="font-size:.8rem; color:var(--muted);">created ' + fmtWhen(row.created_at) +
              ' \u00b7 last used ' + fmtWhen(row.last_used_at) + expiry + '</div>' +
          '</div>' + action +
        '</div>';
    }).join('');
  }

  function renderSessions(rows) {
    const el = document.getElementById('session-list');
    if (!el) return;
    if (!rows.length) { el.textContent = 'No active browser sessions.'; return; }
    el.textContent = rows.length + ' active browser session' + (rows.length === 1 ? '' : 's') +
      '. They survive a server restart and a container rebuild, and end at logout or after ' +
      SESSION_MAX_AGE_DAYS + ' days.';
  }

  async function createPSK() {
    const label = document.getElementById('psk-label');
    const expiry = document.getElementById('psk-expiry');
    const btn = document.getElementById('psk-create-btn');
    const raw = expiry && expiry.value ? Number(expiry.value) : null;
    try {
      if (btn) btn.disabled = true;
      const created = await api.post('psks', { label: label ? label.value : '', expiresInDays: raw });
      if (label) label.value = '';
      showNewPSK(created.key);
      await loadPSKs({ force: true });
    } catch (e) {
      toastApiError(e, 'Could not create an access key');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // The only moment the plaintext key exists outside the browser, so it gets a
  // copy button, fills in the connection snippets, and stays up until the next
  // create. There is deliberately no way to ask for it again.
  function showNewPSK(key) {
    const box = document.getElementById('psk-new');
    const value = document.getElementById('psk-new-value');
    const cmd = document.getElementById('mcp-connect-cmd');
    const json = document.getElementById('mcp-connect-json');
    if (value) value.textContent = key;
    if (box) box.style.display = 'block';
    if (cmd) {
      cmd.textContent = 'claude mcp add --transport http memory-vault ' + MCP_URL +
        ' --header "Authorization: Bearer ' + key + '"';
    }
    if (json) {
      // textContent, not innerHTML: the key is browser-generated so it cannot
      // contain markup today, but this is the one place a secret is written
      // into the page and there is no reason to give it a parser.
      json.textContent = JSON.stringify({
        mcpServers: {
          'memory-vault': {
            type: 'http',
            url: MCP_URL,
            headers: { Authorization: 'Bearer ' + key },
          },
        },
      }, null, 2);
    }
    toast('\ud83d\udd11 Access key created \u2014 copy it now, it is not shown again', 8000);
  }

  async function copyNewPSK() {
    const value = document.getElementById('psk-new-value');
    if (!value || !value.textContent) return;
    try {
      await navigator.clipboard.writeText(value.textContent);
      toast('\ud83d\udccb Copied');
    } catch (_) {
      // The clipboard API needs a secure context, which a plain-HTTP visit to
      // the vault does not have. Selecting the text works everywhere.
      const range = document.createRange();
      range.selectNodeContents(value);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      toast('\ud83d\udccb Selected \u2014 press Ctrl+C', 4000);
    }
  }

  async function revokePSK(id) {
    const row = psksCache.find(r => r.id === id);
    const what = row && row.label ? ' ("' + row.label + '")' : '';
    if (!confirm('Revoke this access key' + what + '?\n\nAny client using it stops working immediately.')) return;
    try {
      await api.delete('psks/' + encodeURIComponent(id));
      await loadPSKs({ force: true });
      toast('\ud83d\uddd1\ufe0f Access key revoked');
    } catch (e) {
      if (e && e.status === 404) { await loadPSKs({ force: true }); toast('\u26a0\ufe0f That key is already gone'); }
      else toastApiError(e, 'Could not revoke the access key');
    }
  }

  // ---- Backup & restore ---------------------------------------------------
  // Savepoints are fetched on demand, never watched on a timer:
  //   - once on initial load (deduped so re-entering the tab is free)
  //   - on manual refresh
  //   - polled only while a backup/restore is actually in flight
  // A job that is already running when the page opens is adopted, so its
  // result is still picked up, but an idle vault makes no requests.
  // ---------------------------------------------------------------------
  let savepointsLoaded = false;
  let savepointsInFlight = null;
  // Same coalescing as the savepoint list, for the same reason: the Users panel
  // is reached from switchTab, from switchServiceTab and from a forced refresh
  // after an action, and three concurrent GETs each rendering the whole table
  // is three renders of the same data.
  let usersLoaded = false;
  let usersInFlight = null;
  let backupTimer = null;
  let backupSettled = true;

  function humanBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    const units = ['KB', 'MB', 'GB', 'TB'];
    let i = -1, v = n;
    do { v = v / 1024; i++; } while (v >= 1024 && i < units.length - 1);
    return v.toFixed(v >= 10 ? 0 : 1) + ' ' + units[i];
  }

  function humanStamp(iso) {
    if (!iso) return 'unknown time';
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    return d.toLocaleString();
  }

  function loadSavepoints(opts) {
    // Coalesces concurrent callers and skips the fetch once loaded, so
    // init() and switchTab('setup') firing together cost one request.
    // Pass {force:true} to reload regardless (manual refresh, after a job).
    const force = !!(opts && opts.force);
    if (savepointsInFlight) return savepointsInFlight;
    if (savepointsLoaded && !force) return Promise.resolve();
    savepointsInFlight = fetchSavepoints().finally(() => { savepointsInFlight = null; });
    return savepointsInFlight;
  }

  function refreshSavepoints() { return loadSavepoints({ force: true }); }

  async function fetchSavepoints() {
    const list = document.getElementById('savepoint-list');
    const sched = document.getElementById('backup-schedule');
    const keep = document.getElementById('backup-keep');
    try {
      const data = await api.get('backup/savepoints');
      const cfg = data.config || {};
      if (keep) keep.textContent = cfg.keep != null ? cfg.keep : '14';
      if (sched) {
        sched.textContent = cfg.enabled
          ? `🗓️ Daily at ${String(cfg.hour).padStart(2,'0')}:${String(cfg.minute).padStart(2,'0')} server time · keeping ${cfg.keep} · ${cfg.directory}`
          : `⏸️ Automatic backups are disabled (MEM_BACKUP_ENABLED=0) · ${cfg.directory}`;
      }
      savepointsLoaded = true;
      renderBackupStatus(data.status);
      renderSavepoints(data.savepoints || []);
      // Adopt a job already in flight (page reopened mid-backup) so its
      // completion still gets picked up. Guarded on backupSettled so the
      // post-completion refresh cannot re-arm a session that already applied
      // its result and double-reload.
      if (data.status && data.status.state === 'running' && backupSettled) startBackupPolling();
    } catch(e) {
      savepointsLoaded = false;
      if (list) list.innerHTML = `<div style="font-size:.9rem; color:var(--danger);">⚠️ Could not load savepoints${e && e.status ? ' (' + e.status + ')' : ''}</div>`;
    }
  }

  function renderSavepoints(savepoints) {
    const list = document.getElementById('savepoint-list');
    if (!list) return;
    if (!savepoints.length) {
      list.innerHTML = `<div style="font-size:.9rem; color:var(--muted);">No savepoints yet. Use <strong>Back up now</strong>, or wait for tonight's scheduled run.</div>`;
      return;
    }
    list.innerHTML = savepoints.map(s => {
      const c = s.counts || {};
      const failed = s.status !== 'complete';
      const meta = failed
        ? `<span style="color:var(--danger);">incomplete</span>`
        : `${c.nodes != null ? c.nodes + ' nodes' : ''}${c.relationships != null ? ', ' + c.relationships + ' links' : ''} · ${humanBytes(s.bytes)}`;
      const reason = s.reason === 'scheduled' ? 'automatic' : (s.reason || 'manual');
      return `<div style="display:flex; gap:.75rem; align-items:center; justify-content:space-between; padding:.6rem .7rem; margin-bottom:.4rem; border:1px solid var(--border); border-radius:8px;">
        <div style="min-width:0;">
          <div style="font-size:.9rem;">${escHtml(humanStamp(s.created_at))} <span style="color:var(--muted);">· ${escHtml(reason)}</span></div>
          <div style="font-size:.8rem; color:var(--muted);">${meta}</div>
        </div>
        <button class="btn btn-sm" style="white-space:nowrap;" ${failed ? 'disabled' : ''}
                onclick="runRestore('${escHtml(s.id)}')">${failed ? 'Unusable' : '♻️ Restore'}</button>
      </div>`;
    }).join('');
  }

  // Pure renderer. It must not fetch or reload anything: a 'done' state
  // re-rendered from a savepoint fetch would otherwise call back into
  // loadSavepoints() and self-perpetuate a request loop.
  function renderBackupStatus(job) {
    const el = document.getElementById('backup-status');
    const btn = document.getElementById('backup-now-btn');
    if (!el) return;
    if (btn) btn.disabled = !!(job && job.state === 'running');
    if (!job || job.state === 'idle') { el.textContent = ''; return; }
    if (job.state === 'running') {
      el.textContent = `🔄 ${job.operation === 'restore' ? 'Restoring' : 'Backing up'}… ${job.message || ''}`;
    } else if (job.state === 'done') {
      el.textContent = `✅ ${job.operation === 'restore' ? 'Restore' : 'Backup'} complete.`;
    } else if (job.state === 'error') {
      el.textContent = `⚠️ ${job.operation === 'restore' ? 'Restore' : 'Backup'} failed: ${job.error || 'unknown error'}`;
    }
  }

  async function runBackupNow() {
    try {
      renderBackupStatus(await api.post('backup/run', {}));
      startBackupPolling();
    } catch(e) {
      // 409 = a reclassify or an earlier backup already holds the lock.
      // startBackupPolling reads the current status and self-terminates.
      if (e && e.status === 409) { toastApiError(e, 'A maintenance job is already running'); startBackupPolling(); }
      else toast('⚠️ Could not start backup');
    }
  }

  async function runRestore(id) {
    const ok = confirm(
      `Restore savepoint ${id}?\n\n` +
      'This REPLACES every memory, diary entry and client with the contents of that savepoint.\n' +
      'Anything saved since then is lost.\n\n' +
      'Recommended: click "Back up now" first to keep the current state.'
    );
    if (!ok) return;
    try {
      renderBackupStatus(await api.post(`backup/restore/${encodeURIComponent(id)}`, {}));
      startBackupPolling();
    } catch(e) {
      if (e && e.status === 409) { toastApiError(e, 'A maintenance job is already running'); startBackupPolling(); }
      else toast('⚠️ Could not start restore');
    }
  }

  // Polling runs only for the lifetime of a single job. stopBackupPolling() is
  // reached on the first terminal state, so an idle vault makes no requests.
  function stopBackupPolling() {
    if (backupTimer) { clearInterval(backupTimer); backupTimer = null; }
  }

  function startBackupPolling() {
    stopBackupPolling();
    backupSettled = false;
    backupTimer = setInterval(backupTick, 2500);
    backupTick();
  }

  async function backupTick() {
    let job = null;
    try {
      job = await api.get('backup/status');
    } catch (_) {
      stopBackupPolling();
      return;
    }
    renderBackupStatus(job);
    if (job && job.state === 'running') return;   // still going — keep watching
    stopBackupPolling();                           // terminal — stop watching
    if (backupSettled || !job || job.state !== 'done') return;
    backupSettled = true;                          // apply completion once only
    try { await applyBackupCompletion(job); } catch (_) {}
  }

  async function applyBackupCompletion(job) {
    if (job.operation === 'restore') {
      // The whole vault just changed underneath us — drop every cached list.
      // allSettled keeps one failing loader from skipping the others.
      memories = []; diaryEntries = []; clientListCache = []; clientActiveMap = {}; graphLoaded = false;
      await Promise.allSettled([loadMemories(), loadClients(), loadDiary()]);
    }
    await refreshSavepoints();
  }
