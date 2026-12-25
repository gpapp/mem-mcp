// live.js - owns the live notes tab: the session list and workspace (loadLiveLanguages, loadLive, renderLive, renderLiveSessions, openLiveTranscription, renderLiveWorkspace, renderLiveSelects, renderLiveControls, renderLiveTranscript, renderLiveSegments, openLiveNoteInMemories, renderLiveNote, renderLiveJob, livePhaseLabel, liveStatusLabel, fmtClock), the live SSE handlers (sseOpen, onLiveJobEvent, onLiveTranscriptionsChanged, upsertLiveSegment, onLiveSegmentAdded/Updated, onLiveTranscriptUpdated/Job, onLiveNoteUpdated, onLiveGateReleased, onLiveGateState), polling and gate helpers (scheduleLivePoll, stopLivePoll, liveJobActive, liveTranscriptJobActive, liveTranscriptJobTerminal, mergeLiveTranscriptJob, liveConflictIsGatePriority, settleLiveGate, waitForLiveGate, awaitLiveGate), recording controls (startLiveRecording, pauseLiveRecording, resumeLiveRecording, stopLiveRecording, cancelLiveStopRefresh, onLiveCaptureStopped, setLiveVu, clearLiveVu, summarizeLive, regenerateLiveTranscript, rebuildLiveNote), transcription actions (createLiveTranscription, renameLiveTranscription, updateLiveScope/Language/Template, edit/save/cancel/deleteLiveSegment, deleteLiveTranscription, switchLiveTab) and the ASR key + skills panel (fetchAsrToken, loadSkills, renderSkills, loadAsrToken, renderAsrToken, saveAsrToken, testAsrToken, clearAsrToken), plus its LIVE_JOB_ACTIVE/LIVE_PHASE_LABELS consts and ASR-key state.
// expects from core.js: api, toast, toastApiError, LiveCapture, saveSessionState, clientFilter, contextFilter, clientListCache and the live state (LIVE_TABS, LIVE_STOP_* constants, liveTab, activeLiveTranscriptionId, liveSessions, liveDetail, liveJob, liveTranscriptJob, the loaded/in-flight flags, poll and gate tokens, liveGatePending/Waiters/Released, liveBackgroundSummarize, liveRecording/livePaused, liveEditingSegmentId, liveOffset); renderPSKs and renderBackupStatus come from service_admin.js (loaded before this file), while escHtml, marked and selectFact are globals or declared later and only read at runtime.
// load-time rule: this file declares functions and its own top-level let/const state only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

  // ── Live notes tab ─────────────────────────────────────────────────────
  //
  // The browser holds only the session cookie; the ASR token lives in
  // sessions.db and is replayed by the WebSocket proxy. Start is disabled
  // until Setup reports a saved key, and the empty state says where to add it.
  //
  // Live job and gate state arrive as SSE messages; there is no /status poll.
  // An idle tab makes no requests.

  const LIVE_JOB_ACTIVE = ['queued', 'running', 'starting'];

  function fmtClock(sec) {
    const total = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const mm = String(m).padStart(2, '0');
    const ss = String(s).padStart(2, '0');
    return h ? h + ':' + mm + ':' + ss : mm + ':' + ss;
  }

  function liveStatusLabel(record) {
    const status = (record && record.status) || 'idle';
    if (status === 'recording') return 'Recording';
    if (status === 'paused') return 'Paused';
    if (status === 'processing') return 'Updating note';
    if (status === 'deferred') return 'Update deferred';
    if (status === 'error') return 'Last update failed';
    return 'Idle';
  }

  async function loadLiveLanguages(force) {
    if (liveLanguagesLoaded && !force) return;
    try {
      const data = await api.get('live/languages');
      const langs = (data && Array.isArray(data.languages)) ? data.languages : [];
      const sel = document.getElementById('live-language');
      if (!sel) return;
      const current = (liveDetail && liveDetail.transcription &&
        liveDetail.transcription.language) || sel.value || 'auto';
      const autoLabel = (data && data.supports_auto === false)
        ? 'Auto language (English fallback)' : 'Auto language';
      let html = '<option value="auto">' + escHtml(autoLabel) + '</option>';
      html += langs.filter(l => l && l.code).map(l =>
        '<option value="' + escHtml(l.code) + '">' +
        escHtml(l.name || l.code) + '</option>').join('');
      const known = current === 'auto' ||
        langs.some(l => l && String(l.code) === String(current));
      if (!known && current) {
        html += '<option value="' + escHtml(current) + '">' +
          escHtml(current) + '</option>';
      }
      sel.innerHTML = html;
      sel.value = current;
      liveLanguagesLoaded = true;
    } catch (e) {
      // Keep the static fallback options already in the select.
    }
  }

  async function loadLive(opts) {
    const force = !!(opts && opts.force);
    const staleIf = opts && typeof opts.staleIf === 'function' ? opts.staleIf : null;
    if (livePendingSelection) return;
    const selectionAtStart = liveSelectionToken;
    const stale = () => (
      selectionAtStart !== liveSelectionToken ||
      !!livePendingSelection ||
      (staleIf ? staleIf() : false)
    );
    if (liveLoadInFlight) return liveLoadInFlight;
    if (liveLoaded && !force && liveSessions.length) {
      if (stale()) return;
      renderLive();
      return;
    }
    liveLoadInFlight = (async () => {
      try {
        const data = await api.get('live/transcriptions');
        if (stale()) return;
        liveSessions = data.transcriptions || [];
        liveLoaded = true;
        renderLiveSessions();
        const known = liveSessions.some(t => t.id === activeLiveTranscriptionId);
        if (!known) activeLiveTranscriptionId = liveSessions.length ? liveSessions[0].id : null;
        if (activeLiveTranscriptionId) {
          await openLiveTranscription(activeLiveTranscriptionId, {
            force: force,
            silent: true,
            background: true,
            staleIf: staleIf || undefined,
          });
        } else {
          liveDetail = null;
          renderLiveWorkspace();
        }
      } catch (e) {
        if (stale()) return;
        const el = document.getElementById('live-session-list');
        if (el) el.innerHTML = '<div class="empty">⚠️ Could not load transcriptions' +
          (e && e.status ? ' (' + e.status + ')' : '') + '</div>';
      } finally {
        liveLoadInFlight = null;
      }
    })();
    return liveLoadInFlight;
  }

  function renderLive() {
    renderLiveSessions();
    renderLiveWorkspace();
  }

  function renderLiveSessions() {
    const el = document.getElementById('live-session-list');
    if (!el) return;
    if (!liveSessions.length) {
      el.innerHTML = '<div class="empty">No recordings yet.<br>Press <strong>＋ New recording</strong>.</div>';
      return;
    }
    el.innerHTML = liveSessions.map(t => {
      const active = t.id === activeLiveTranscriptionId;
      const scope = [t.clientName, t.contextName].filter(Boolean).join(' / ');
      const meta = [liveStatusLabel(t), (t.segmentCount || 0) + ' segments', scope]
        .filter(Boolean).join(' · ');
      return '<div class="live-session' + (active ? ' active' : '') + '"' +
        ' onclick="openLiveTranscription(\'' + escHtml(t.id) + '\')">' +
        '<div class="live-session-title">' + escHtml(t.name || 'Untitled recording') + '</div>' +
        '<div class="live-session-meta">' + escHtml(meta) + '</div></div>';
    }).join('');
  }

  async function openLiveTranscription(id, opts) {
    opts = opts || {};
    const background = !!opts.background;
    if (background && livePendingSelection) return;
    if (liveRecording && id !== activeLiveTranscriptionId) {
      toast('⚠️ Stop or pause the current recording before switching');
      return;
    }
    if (!background) {
      liveSelectionToken += 1;
      livePendingSelection = null;
    }
    if (!opts.force && id === activeLiveTranscriptionId && liveDetail &&
        liveDetail.transcription && liveDetail.transcription.id === id) {
      renderLive();
      if (!background && !opts.silent) pushViewHistory();
      return;
    }
    const selectionToken = liveSelectionToken;
    const autoToken = background ? ++liveAutoOpenToken : 0;
    if (!background) livePendingSelection = { token: selectionToken, id: id };
    const staleResponse = () => {
      if (selectionToken !== liveSelectionToken) return true;
      if (background && (autoToken !== liveAutoOpenToken || livePendingSelection)) return true;
      return typeof opts.staleIf === 'function' && opts.staleIf();
    };
    try {
      const detail = await api.get('live/transcriptions/' + encodeURIComponent(id));
      if (staleResponse()) return;
      const sameLoaded = activeLiveTranscriptionId === id && liveDetail &&
        liveDetail.transcription && liveDetail.transcription.id === id;
      const previousTranscript = sameLoaded ? liveDetail.transcript : null;
      const previousTranscriptJob = sameLoaded ? liveTranscriptJob : null;
      const incomingTranscript = detail.transcript || {
        text: '', revision: 0, updatedAt: null, throughSeq: 0,
      };
      const currentRevision = Number(
        (previousTranscript && previousTranscript.revision) || 0);
      const incomingRevision = Number(incomingTranscript.revision || 0);
      activeLiveTranscriptionId = id;
      liveDetail = detail;
      liveDetail.transcript = (sameLoaded && incomingRevision < currentRevision)
        ? previousTranscript : incomingTranscript;
      liveJob = detail.job || null;
      liveTranscriptJob = mergeLiveTranscriptJob(
        detail.transcriptJob || null, previousTranscriptJob);
      liveLoadedTranscriptionId = id;
      liveEditingSegmentId = null;
      liveOffset = (detail.segments || []).reduce((m, s) => Math.max(m, Number(s.endSec) || 0), 0);
      if (!liveRecording) {
        livePaused = detail.transcription && detail.transcription.status === 'paused';
      }
      renderLive();
      scheduleLivePoll();
      if (!background && !opts.silent) pushViewHistory();
    } catch (e) {
      if (staleResponse()) return;
      toastApiError(e, 'Could not open that transcription');
    } finally {
      if (!background && livePendingSelection &&
          livePendingSelection.token === selectionToken) {
        livePendingSelection = null;
      }
    }
  }

  function renderLiveWorkspace() {
    const empty = document.getElementById('live-empty');
    const workspace = document.getElementById('live-workspace');
    if (!empty || !workspace) return;
    const has = !!(liveDetail && liveDetail.transcription);
    empty.style.display = has ? 'none' : 'block';
    workspace.classList.toggle('active', has);
    if (!has) return;

    const t = liveDetail.transcription;
    const name = document.getElementById('live-name');
    if (name && document.activeElement !== name) name.value = t.name || '';
    renderLiveSelects(t);
    renderLiveTranscript();
    renderLiveSegments();
    renderLiveNote();
    renderLiveControls(t);
  }

  function renderLiveSelects(t) {
    const clientSel = document.getElementById('live-client');
    const contextSel = document.getElementById('live-context');
    if (!clientSel || !contextSel) return;
    const clients = clientListCache || [];
    const currentClient = t.clientId || '';
    clientSel.innerHTML = '<option value="">No client</option>' + clients.map(c =>
      '<option value="' + escHtml(c.id) + '">' + escHtml(c.name) + '</option>').join('');
    clientSel.value = currentClient;
    const client = clients.find(c => c.id === currentClient);
    const contexts = (client && client.contexts) || [];
    contextSel.innerHTML = '<option value="">No project</option>' + contexts.map(c =>
      '<option value="' + escHtml(c.id) + '">' + escHtml(c.name) + '</option>').join('');
    contextSel.value = t.contextId || '';
    // A job reads the current scope to choose candidate facts, so a change
    // mid-flight is refused by the server and should not look available here.
    const locked = liveRecording || liveJobActive(liveJob) ||
      !!(t && (t.liveActive || t.controlledElsewhere));
    clientSel.disabled = locked;
    contextSel.disabled = locked;
    if (clientSel) clientSel.disabled = locked || !clients.length;
    if (contextSel) contextSel.disabled = locked || !contexts.length;
    const lang = document.getElementById('live-language');
    if (lang) { lang.value = t.language || 'auto'; lang.disabled = locked; }
    const tmpl = document.getElementById('live-template');
    if (tmpl) { tmpl.value = t.noteTemplate || ''; tmpl.disabled = locked; }
  }

  function renderLiveControls(t) {
    const start = document.getElementById('live-start-btn');
    const pause = document.getElementById('live-pause-btn');
    const resume = document.getElementById('live-resume-btn');
    const stop = document.getElementById('live-stop-btn');
    const del = document.getElementById('live-delete-btn');
    const update = document.getElementById('live-update-btn');
    const rebuild = document.getElementById('live-rebuild-btn');
    const token = document.getElementById('live-token-missing');
    const state = document.getElementById('live-state');
    if (token) token.classList.toggle('show', !asrTokenSet);
    const liveActive = !!(t && t.liveActive);
    const elsewhere = !!(t && t.controlledElsewhere);
    // `t.status === 'recording'` is the other half of the Start guard: the
    // local flag is cleared the instant a capture ends (including when one
    // never became active), and a row the server has not yet repaired still
    // names a recording. Starting against it is a guaranteed 409.
    if (start) start.disabled = !asrTokenSet || liveRecording || liveActive || elsewhere || (t && t.status === 'recording');
    if (pause) pause.disabled = !liveRecording || livePaused || elsewhere;
    if (resume) resume.disabled = !liveRecording || !livePaused || elsewhere;
    if (stop) stop.disabled = !liveRecording || elsewhere;
    const busy = liveJobActive(liveJob);
    const transcriptBusy = liveTranscriptJobActive(liveTranscriptJob);
    // `liveGatePending` is the gate the server still holds, which outlives the
    // browser's own pause/stop. Without it the buttons are enabled during the
    // tail drain and every click there is a 409. Note actions stay disabled
    // for the whole recording in both background modes: audio wins and the
    // server triggers the note on pause/stop.
    if (del) del.disabled = liveRecording || liveActive || elsewhere || busy || transcriptBusy || liveGatePending;
    if (update) update.disabled = liveRecording || busy || transcriptBusy || (liveGatePending && !liveBackgroundSummarize);
    if (rebuild) rebuild.disabled = liveRecording || busy || transcriptBusy || (liveGatePending && !liveBackgroundSummarize);
    if (state) {
      if (elsewhere) state.textContent = (t && t.status === 'recording')
        ? 'Recording in another browser — view only.'
        : 'Paused in another browser — view only.';
      else if (liveActive && !liveRecording) state.textContent = (t && t.status === 'recording')
        ? 'Recording in another tab — view only.'
        : 'Paused in another tab — view only.';
      else if (liveGatePending && !liveBackgroundSummarize) state.textContent = 'Finishing the last seconds…';
      else if (liveRecording && livePaused) state.textContent = 'Paused — the current section is being summarised.';
      else if (liveRecording) state.textContent = 'Recording — audio is being transcribed.';
      else state.textContent = liveStatusLabel(t) + (t.segmentCount ? ' · ' + t.segmentCount + ' segments' : '');
    }
  }

  function renderLiveTranscript() {
    const el = document.getElementById('live-reconstructed-transcript');
    const state = document.getElementById('live-transcript-state');
    const transcript = (liveDetail && liveDetail.transcript) || { text: '' };
    const processedText = typeof transcript.text === 'string' ? transcript.text : '';
    const segments = (liveDetail && liveDetail.segments) || [];
    const pendingField = s => s && s.reconstructed === false &&
      String(s.pendingText != null ? s.pendingText : s.text || '').trim();
    const pending = segments.filter(pendingField);
    const pendingRaw = pending.map(s =>
      String(s.pendingText != null ? s.pendingText : s.text || '').trim()
    ).join(' ');
    if (el) {
      if (processedText && pendingRaw) {
        el.innerHTML = escHtml(processedText.replace(/\s+$/, '')) +
          ' <span class="live-pending-raw">' +
          escHtml(pendingRaw) + '</span>';
      } else if (processedText) {
        el.innerHTML = '';
        el.textContent = processedText;
      } else if (pendingRaw) {
        el.innerHTML = '<span class="live-pending-raw">' +
          escHtml(pendingRaw) + '</span>';
      } else {
        el.textContent = '';
        el.innerHTML = '<div class="empty">No reconstructed speech yet.</div>';
      }
    }
    if (state) {
      const job = liveTranscriptJob;
      let line = '';
      if (job) {
        if (job.status === 'error') {
          line = '⚠️ Transcript reconstruction failed' +
            (job.error ? ': ' + job.error : '');
        } else if (liveTranscriptJobActive(job)) {
          line = 'Reconstructing speech…';
        } else if (job.status === 'deferred') {
          line = 'Transcript reconstruction deferred' +
            (job.error ? ': ' + job.error : '');
        }
      }
      state.textContent = line;
    }
  }

  function renderLiveSegments() {
    const el = document.getElementById('live-segments');
    const count = document.getElementById('live-segment-count');
    const rawCount = document.getElementById('live-raw-count');
    const segments = (liveDetail && liveDetail.segments) || [];
    if (rawCount) rawCount.textContent = String(segments.length);
    if (!el) return;
    if (count) count.textContent = segments.length ? segments.length + ' segment' + (segments.length === 1 ? '' : 's') : '';
    if (!segments.length) {
      el.innerHTML = '<div class="empty">No segments yet. Start recording to capture speech.</div>';
      return;
    }
    // One speaker run reads as a paragraph: the timestamp and the speaker name
    // belong to the first turn of the run, not to every fragment. A live turn
    // ends on 320ms of silence, so one spoken sentence arrives as several
    // segments and repeating the label turned the pane into a list of captions.
    let runSpeaker = null;
    el.innerHTML = segments.map(s => {
      const editing = s.id === liveEditingSegmentId;
      const continued = s.speaker === runSpeaker;
      runSpeaker = s.speaker;
      const speaker = (!continued && s.speaker) ? '<div class="live-segment-speaker">' + escHtml(s.speaker) + '</div>' : '';
      const body = editing
        ? '<textarea id="live-seg-edit-' + escHtml(s.id) + '">' + escHtml(s.text || '') + '</textarea>' +
          '<div style="margin-top:.35rem;display:flex;gap:.35rem;">' +
          '<button class="btn btn-sm btn-primary" onclick="saveLiveSegment(\'' + escHtml(s.id) + '\')">Save</button>' +
          '<button class="btn btn-sm" onclick="cancelLiveSegmentEdit()">Cancel</button></div>'
        : '<div class="live-segment-text">' + escHtml(s.text || '') + '</div>';
      const t = liveDetail && liveDetail.transcription;
      const actions = editing || liveRecording ||
        !!(t && (t.liveActive || t.controlledElsewhere)) ? '' :
        '<div class="live-segment-actions">' +
        '<button class="btn" title="Edit segment" aria-label="Edit segment" onclick="editLiveSegment(\'' + escHtml(s.id) + '\')">' + icon('edit') + '</button>' +
        '<button class="btn" title="Delete segment" aria-label="Delete segment" onclick="deleteLiveSegment(\'' + escHtml(s.id) + '\')">' + icon('trash') + '</button></div>';
      // The time cell stays in place but empty, so the text column does not
      // shift left under the run it belongs to.
      return '<div class="live-segment">' +
        '<div class="live-segment-time">' + (continued ? '' : fmtClock(s.startSec)) + '</div>' +
        '<div class="live-segment-body">' + speaker + body + '</div>' + actions + '</div>';
    }).join('');
  }

  function openLiveNoteInMemories() {
    const note = liveDetail && liveDetail.note;
    if (note) showFactInMemories(note.id);
  }

  function renderLiveNote() {
    const body = document.getElementById('live-note-body');
    const refs = document.getElementById('live-references');
    const saved = document.getElementById('live-note-saved');
    const title = document.getElementById('live-note-title');
    const open = document.getElementById('live-open-note-btn');
    if (!body) return;
    const note = liveDetail && liveDetail.note;
    if (title) title.textContent = note && note.name ? note.name : '';
    if (open) open.disabled = !note;
    if (!note) {
      body.innerHTML = '<div class="live-note-empty">Nothing summarised yet. Pause or stop the recording to update the note.</div>';
      if (refs) refs.innerHTML = '';
      if (saved) saved.textContent = '';
    } else {
      body.innerHTML = marked.parse(note.text || '');
      const list = note.references || [];
      if (refs) {
        refs.innerHTML = list.map(r =>
          '<span class="live-ref-badge" onclick="showFactInMemories(\'' + escHtml(r.id) + '\')" ' +
          'title="Open this fact">🔗 ' + escHtml(r.name || r.id) + '</span>').join('');
      }
      if (saved) saved.textContent = list.length ? list.length + ' referenced fact' + (list.length === 1 ? '' : 's') : 'Saved';
    }
    renderLiveJob();
  }

  // The job payload carries the phase, but the banner used to say only
  // "Updating the note": a compaction or template-selection pass then looked
  // like a stalled update. An unknown phase falls back to the raw name.
  const LIVE_PHASE_LABELS = {
    queued: 'Queued', summarising: 'Updating the note', compacting: 'Compacting',
    formatting: 'Formatting', committing: 'Saving', done: 'Done',
    deferred: 'Paused', error: 'Failed',
  };
  function livePhaseLabel(phase) { return LIVE_PHASE_LABELS[phase] || phase || ''; }

  function renderLiveJob() {
    const el = document.getElementById('live-job-banner');
    if (!el) return;
    const job = liveJob;
    el.className = 'live-job-banner';
    if (!job || !job.status || job.status === 'idle' || job.status === 'done') {
      el.textContent = '';
      return;
    }
    el.classList.add('show');
    if (job.status === 'error') {
      el.classList.add('error');
      el.textContent = '⚠️ Note update failed: ' + (job.error || 'unknown error') +
        '. The transcript is intact — try Update now again.';
      return;
    }
    el.classList.add('warn');
    if (job.status === 'deferred') {
      el.textContent = '⏸ Update paused — recording resumed before it could save. ' +
        'The transcript is safe; pause again to summarise it.';
      return;
    }
    let text = '⏳ ' + (livePhaseLabel(job.phase) || 'Updating the note') +
      (job.window && job.windows > 1
        ? ' · window ' + job.window + '/' + job.windows : '') +
      (job.consumedSegments ? ' (' + job.consumedSegments + ' segments so far)' : '') + '…';
    // A tool round is the slowest, least legible part of a window; naming the
    // call makes a long lookup read as work instead of a hang.
    if (job.tool) {
      text += '\n🔧 ' + job.tool +
        (job.toolCalls > 1 ? ' · ' + job.toolCalls + ' calls' : '');
    }
    el.textContent = text;
  }

  function stopLivePoll() {
    if (livePollTimer) { clearTimeout(livePollTimer); livePollTimer = null; }
    livePollToken++;
  }

  function liveJobActive(job) {
    return !!(job && LIVE_JOB_ACTIVE.indexOf(job.status) !== -1);
  }

  function liveTranscriptJobActive(job) {
    return !!(job && (job.status === 'queued' || job.status === 'running'));
  }

  function liveTranscriptJobTerminal(job) {
    return !!(job && (job.status === 'done' || job.status === 'error'
                      || job.status === 'deferred'));
  }

  function mergeLiveTranscriptJob(incoming, current) {
    if (!incoming) return current || null;
    if (!current) return incoming;
    if (current.transcriptionId && incoming.transcriptionId &&
        current.transcriptionId !== incoming.transcriptionId) {
      return incoming;
    }
    const inRev = Number(incoming.revision || 0);
    const curRev = Number(current.revision || 0);
    if (liveTranscriptJobTerminal(current)) {
      if (!liveTranscriptJobTerminal(incoming) && inRev < curRev) {
        return current;
      }
      if (liveTranscriptJobTerminal(incoming) && inRev < curRev) {
        return current;
      }
      return incoming;
    }
    if (liveTranscriptJobTerminal(incoming)) return incoming;
    if (current.status === 'running' && incoming.status === 'queued') {
      return current;
    }
    if (inRev < curRev) return current;
    return incoming;
  }

  function liveConflictIsGatePriority(err) {
    const detail = String((err && (err.detail || err.message)) || '');
    return /audio has priority/i.test(detail);
  }

  function sseOpen() {
    return !!(sseSource && sseSource.readyState === 1);
  }

  // One push says more than the poll ever did: the whole job snapshot, the
  // moment it changes. `liveJobActive` is hoisted, so this is safe to call
  // from a listener registered before the definition below.
  function onLiveJobEvent(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    liveJob = data;
    renderLiveJob();
    // Guarded: an event can arrive before a transcription is open in the pane,
    // and `renderLiveControls(null)` reads the record to label the state.
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
    if (liveJobActive(liveJob)) {
      // The next push drives the panel; there is no HTTP status poll.
      return;
    }
    stopLivePoll();
    // Terminal: the transcription row and the segment list changed too, and
    // one detail read is cheaper than pushing every segment.
    openLiveTranscription(data.transcriptionId, {
      force: true, silent: true, background: true,
    });
  }

  function onLiveTranscriptionsChanged(data) {
    if (!data || !data.transcriptionId) return;
    loadLive({ force: true });
  }

  function upsertLiveSegment(segment) {
    if (!segment || !segment.id) return;
    if (!liveDetail || !liveDetail.transcription) return;
    const segments = liveDetail.segments = liveDetail.segments || [];
    const idx = segments.findIndex(item => item.id === segment.id);
    if (idx >= 0) segments[idx] = Object.assign({}, segments[idx], segment);
    else segments.push(segment);
    segments.sort((a, b) => {
      const av = Number(a.startSec || 0), bv = Number(b.startSec || 0);
      if (av !== bv) return av - bv;
      return Number(a.seq || 0) - Number(b.seq || 0);
    });
    liveDetail.transcription.segmentCount = segments.length;
    liveOffset = Math.max(liveOffset, Number(segment.endSec) || 0);
    renderLiveSegments();
    renderLiveTranscript();
  }

  function onLiveSegmentAdded(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    upsertLiveSegment(data.segment);
  }

  function onLiveSegmentUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    upsertLiveSegment(data.segment);
  }

  function onLiveTranscriptUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    if (!liveDetail || !liveDetail.transcription) return;
    if (!data.transcript) return;
    const current = Number((liveDetail.transcript && liveDetail.transcript.revision) || 0);
    const incoming = Number(data.transcript.revision || 0);
    if (!(incoming > current)) return;
    liveDetail.transcript = data.transcript;
    if (Array.isArray(data.reconstructedSegmentIds)) {
      const done = new Set(data.reconstructedSegmentIds.map(String));
      (liveDetail.segments || []).forEach(s => {
        if (s && done.has(String(s.id))) s.reconstructed = true;
      });
    }
    renderLiveTranscript();
  }

  function onLiveTranscriptJob(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    const merged = mergeLiveTranscriptJob(data, liveTranscriptJob);
    if (!merged || merged === liveTranscriptJob) return;
    liveTranscriptJob = merged;
    renderLiveTranscript();
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function onLiveNoteUpdated(data) {
    if (!data || !data.transcriptionId) return;
    if (data.transcriptionId !== activeLiveTranscriptionId) return;
    if (!liveDetail || !liveDetail.transcription) return;
    if (!data.note) return;
    liveDetail.note = data.note;
    if (!liveDetail.note.references) liveDetail.note.references = [];
    liveDetail.transcription.noteId = data.note.id;
    liveDetail.transcription.noteTitle = data.note.name;
    renderLiveNote();
    renderLiveSessions();
  }

  function onLiveGateReleased(data) {
    const id = data && data.transcriptionId;
    if (id && activeLiveTranscriptionId && id !== activeLiveTranscriptionId) return;
    liveGatePending = false;
    // Remembered, not just delivered: the waiter for this release is usually
    // registered a second or two later (the stop handler waits 1.8 s for the
    // server's segment writer), and a push nobody was listening for is
    // indistinguishable from a push that never came.
    if (id) liveGateReleased = { id, at: Date.now() };
    // Wake anybody awaiting the release before re-rendering, so a click that
    // was queued behind the gate does not also trip the poll fallback.
    const waiters = liveGateWaiters;
    liveGateWaiters = [];
    waiters.forEach(resolve => { try { resolve(true); } catch (e) {} });
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function onLiveGateState(data) {
    if (!data || data.recording !== false || !liveGatePending) return;
    liveGatePending = false;
    if (activeLiveTranscriptionId) {
      liveGateReleased = { id: activeLiveTranscriptionId, at: Date.now() };
    }
    const waiters = liveGateWaiters;
    liveGateWaiters = [];
    waiters.forEach(resolve => { try { resolve(true); } catch (e) {} });
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  function scheduleLivePoll() {
    // Live status is delivered as SSE messages (`live_note_job`,
    // `live_gate_released`, `live_gate_state`), never by polling `/status`.
    stopLivePoll();
  }

  async function createLiveTranscription() {
    const suggested = 'Live notes — ' + new Date().toLocaleString();
    const name = prompt('Name this recording', suggested);
    if (name === null) return;
    const body = { name: name.trim() || suggested, language: 'auto' };
    // A specific client filter is a useful default; 'all'/'active' are not ids.
    if (clientFilter && clientFilter !== 'all' && clientFilter !== 'active') body.clientId = clientFilter;
    if (contextFilter) body.contextId = contextFilter;
    try {
      const data = await api.post('live/transcriptions', body);
      const t = data.transcription;
      liveLoaded = false;
      await loadLive({force: true});
      await openLiveTranscription(t.id, {force: true});
      toast('🎙️ Recording created');
    } catch (e) {
      toastApiError(e, 'Could not create a recording');
    }
  }

  async function renameLiveTranscription() {
    const input = document.getElementById('live-name');
    if (!input || !liveDetail || !liveDetail.transcription) return;
    const name = input.value.trim();
    if (!name || name === liveDetail.transcription.name) return;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {name: name});
      liveDetail = detail;
      liveSessions = liveSessions.map(t => t.id === detail.transcription.id ? detail.transcription : t);
      renderLiveSessions();
    } catch (e) {
      toastApiError(e, 'Could not rename the recording');
      renderLiveWorkspace();
    }
  }

  async function updateLiveScope() {
    if (!liveDetail || !liveDetail.transcription) return;
    const clientId = document.getElementById('live-client').value || null;
    const previousClient = liveDetail.transcription.clientId || null;
    // The old project belongs to the old client, so carrying its id into a
    // client change asks the server for a cross-client pair and is refused.
    const contextId = clientId === previousClient
      ? (document.getElementById('live-context').value || null)
      : null;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {
        clientId: clientId, contextId: clientId ? contextId : null,
      });
      liveDetail = detail;
      liveBackgroundSummarize = !!detail.backgroundSummarize;
      liveJob = detail.job || liveJob;
      liveSessions = liveSessions.map(t => t.id === detail.transcription.id ? detail.transcription : t);
      renderLive();
      toast('Scope updated');
    } catch (e) {
      toastApiError(e, 'Could not update the client or project');
      renderLiveWorkspace();
    }
  }

  async function updateLiveLanguage() {
    if (!liveDetail || !liveDetail.transcription) return;
    const lang = document.getElementById('live-language').value || 'auto';
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {language: lang});
      liveDetail = detail;
      toast('Language set to ' + lang);
    } catch (e) {
      toastApiError(e, 'Could not update the language');
      renderLiveWorkspace();
    }
  }

  async function updateLiveTemplate() {
    if (!liveDetail || !liveDetail.transcription) return;
    const el = document.getElementById('live-template');
    const noteTemplate = (el && el.value) ? el.value : null;
    try {
      const detail = await api.patch('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id), {noteTemplate: noteTemplate});
      liveDetail = detail;
      const label = (el && el.options[el.selectedIndex]) ? el.options[el.selectedIndex].text : (noteTemplate || 'Auto');
      toast('Note template: ' + label);
    } catch (e) {
      toastApiError(e, 'Could not update the note template');
      renderLiveWorkspace();
    }
  }

  function editLiveSegment(id) {
    liveEditingSegmentId = id;
    renderLiveSegments();
  }

  function cancelLiveSegmentEdit() {
    liveEditingSegmentId = null;
    renderLiveSegments();
  }

  async function saveLiveSegment(id) {
    const el = document.getElementById('live-seg-edit-' + id);
    if (!el || !liveDetail) return;
    try {
      const data = await api.patch(
        'live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id) +
        '/segments/' + encodeURIComponent(id), {text: el.value});
      const idx = (liveDetail.segments || []).findIndex(s => s.id === id);
      if (idx !== -1) liveDetail.segments[idx] = data.segment;
      liveEditingSegmentId = null;
      renderLiveSegments();
      toast('Segment updated');
    } catch (e) {
      toastApiError(e, 'Could not update the segment');
    }
  }

  async function deleteLiveSegment(id) {
    if (!liveDetail) return;
    if (!confirm('Delete this transcript segment? If it has already been summarised, the note will be updated to remove its section.')) return;
    try {
      await api.delete('live/transcriptions/' + encodeURIComponent(liveDetail.transcription.id) +
        '/segments/' + encodeURIComponent(id));
      liveDetail.segments = (liveDetail.segments || []).filter(s => s.id !== id);
      renderLiveSegments();
      toast('Segment deleted');
    } catch (e) {
      toastApiError(e, 'Could not delete the segment');
    }
  }

  // The server keeps the audio gate closed until its segment writer and the ASR
  // tail are finished, which outlives the browser's own stop/pause by a second
  // or three. Asking it is the only honest answer to "may I summarise yet" --
  // the local flags are a guess, and acting on the guess is what made a pause
  // answer 409 on its own summarise.
  //
  // A push settles it: `live_gate_released` arrives the moment the gate opens,
  // and `live_gate_state` on SSE connect covers a reconnect. There is no
  // `/status` poll.
  async function settleLiveGate(id, timeoutMs) {
    // The push settles this, and it usually arrived before this was called.
    // `liveGateReleased` is the event we kept for exactly that ordering.
    if (liveGateReleased && liveGateReleased.id === id) {
      liveGateReleased = null;
      return true;
    }
    const waitMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 1500;
    return await waitForLiveGate(waitMs);
  }

  function waitForLiveGate(timeoutMs) {
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        liveGateWaiters = liveGateWaiters.filter(fn => fn !== done);
        resolve(false);
      }, timeoutMs);
      const done = (value) => {
        clearTimeout(timer);
        resolve(value);
      };
      liveGateWaiters.push(done);
    });
  }

  function awaitLiveGate(id, timeoutMs) {
    if (!liveGatePending) return Promise.resolve(true);
    return settleLiveGate(id, timeoutMs).then(free => {
      liveGatePending = false;
      renderLiveControls(liveDetail && liveDetail.transcription);
      return free;
    });
  }

  async function summarizeLive() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveGatePending && !liveBackgroundSummarize) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveRecording) {
      toast('⚠️ Stop the recording first — audio has priority');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    const id = liveDetail.transcription.id;
    try {
      const data = await api.post('live/transcriptions/' + encodeURIComponent(id) + '/summarize', {});
      liveJob = data.job || liveJob;
      renderLiveJob();
      renderLiveControls(liveDetail.transcription);
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        // The race the disabled buttons exist to avoid, so the answer is to
        // wait for the gate rather than to report a failure the user cannot act on.
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Update now again');
        return;
      }
      if (e && e.status === 409) {
        // A transcript reconstruction or note job is already running, or the
        // button state was stale: refresh the panel instead of waiting on a
        // gate release that may never come.
        toastApiError(e, 'Could not summarise the transcript');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not summarise the transcript');
    }
  }

  async function regenerateLiveTranscript() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveGatePending && !liveBackgroundSummarize) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveRecording) {
      toast('⚠️ Stop the recording first — audio has priority');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    if (!confirm('Regenerate the transcript from the raw segments? Manual transcript edits are replaced.')) return;
    const id = liveDetail.transcription.id;
    try {
      const data = await api.post('live/transcriptions/' + encodeURIComponent(id) + '/regenerate', {});
      liveJob = data.job || liveJob;
      renderLiveJob();
      renderLiveControls(liveDetail.transcription);
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Update now again');
        return;
      }
      if (e && e.status === 409) {
        toastApiError(e, 'Could not regenerate the transcript');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not regenerate the transcript');
    }
  }

  async function rebuildLiveNote() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) { toast('⚠️ Stop the recording before rebuilding the note'); return; }
    if (liveGatePending) {
      toast('⏳ Still finishing the last seconds — try again in a moment');
      return;
    }
    if (liveTranscriptJobActive(liveTranscriptJob)) {
      toast('⏳ Reconstructing the transcript — try again in a moment');
      return;
    }
    if (!confirm('Rebuild the note from the whole transcript? This replaces the current note text and loses any manual edits.')) return;
    const id = liveDetail.transcription.id;
    const url = 'live/transcriptions/' + encodeURIComponent(id) + '/reprocess';
    try {
      let data = await api.post(url, {mode: 'all'});
      if (data.job && data.job.status === 'up_to_date') {
        if (!confirm('The note is already up to date. Rebuild it anyway?')) return;
        data = await api.post(url, {mode: 'all', force: true});
      }
      liveJob = data.job || liveJob;
      liveTab = 'notes';
      renderLive();
      renderLiveJob();
      scheduleLivePoll();
    } catch (e) {
      if (e && e.status === 409 && liveConflictIsGatePriority(e)) {
        liveGatePending = true;
        renderLiveControls(liveDetail.transcription);
        await awaitLiveGate(id);
        toast('⏳ Audio had priority — press Rebuild note again');
        return;
      }
      if (e && e.status === 409) {
        toastApiError(e, 'Could not rebuild the note');
        try {
          await openLiveTranscription(id, {
            force: true, silent: true, background: true,
          });
        } catch (_) {}
        return;
      }
      toastApiError(e, 'Could not rebuild the note');
    }
  }

  /* The level meter. It is lit only while a capture is actually sending: the
     capture emits `level` only for blocks it sent, so a paused or stopped
     recorder cannot leave the bars standing at the last level and read as live. */
  function setLiveVu(level) {
    const vu = document.getElementById('live-vu');
    if (!vu) return;
    const n = vu.children.length;
    if (!n) return;
    const clamped = Math.max(0, Math.min(1, Number(level) || 0));
    const lit = Math.round(clamped * n);
    vu.classList.add('on');
    for (let i = 0; i < n; i++) {
      const bar = vu.children[i];
      const on = i < lit;
      bar.style.height = on ? (35 + Math.round(65 * (i + 1) / n)) + '%' : '15%';
      bar.style.background = on ? '' : 'var(--border)';
    }
  }

  function clearLiveVu() {
    const vu = document.getElementById('live-vu');
    if (!vu) return;
    vu.classList.remove('on');
    for (let i = 0; i < vu.children.length; i++) {
      vu.children[i].style.height = '15%';
      vu.children[i].style.background = 'var(--border)';
    }
  }

  async function startLiveRecording() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) return;
    // The row can outlive the socket that set it (a reload, a restart, a
    // dropped stream): the server repairs such rows on read, but a client
    // that looks free while the row is still `recording` would send every
    // press into the server's 409. Ask again instead of proceeding.
    if (liveDetail.transcription.status === 'recording') {
      toast('⚠️ The server still shows this recording as active — wait a moment and try again');
      return;
    }
    if (liveDetail.transcription.controlledElsewhere) {
      toast('⚠️ This recording is active in another browser — control it there');
      return;
    }
    if (liveDetail.transcription.liveActive) {
      toast('⚠️ This recording is already active in another tab — control it there');
      return;
    }
    if (!asrTokenSet) {
      await loadAsrToken({force: true});
      if (!asrTokenSet) {
        toast('⚠️ Save your asr-mcp key in Setup first');
        return;
      }
    }
    // A recording closes the gate: any remembered release is from before it.
    liveGateReleased = null;
    cancelLiveStopRefresh();
    stopLivePoll();
    const startToken = ++liveStartToken;
    liveRecording = true;
    livePaused = false;
    renderLiveControls(liveDetail.transcription);
    const id = liveDetail.transcription.id;
    const handlers = {
      open: () => { liveRecording = true; renderLiveControls(liveDetail.transcription); },
      message: (payload) => {
        if (!payload || typeof payload !== 'object') return;
        if (payload.type === 'transcript') {
          // Raw segments arrive from the persisted live_segment_added SSE
          // event below; the socket message is kept for protocol compatibility.
        } else if (payload.type === 'paused') {
          // The server released the gate before it sent this, and its pause
          // pipeline owns the note update after reconstructing the transcript.
          liveGatePending = false;
          livePaused = true;
          renderLiveControls(liveDetail.transcription);
        } else if (payload.type === 'resumed') {
          livePaused = false;
          renderLiveControls(liveDetail.transcription);
        } else if (payload.type === 'error') {
          toast('⚠️ ' + (payload.message || 'The transcription service reported an error'));
        } else if (payload.type === 'empty') {
          // asr-mcp's speech gate rejected the turn. One rejected turn is
          // ordinary (a cough, a door), but a session where EVERY turn is
          // rejected looks live -- meter moving, socket open -- and stays
          // empty forever. The score is the only evidence the user can act
          // on: a low one means the microphone is picking up something that
          // is not speech.
          const score = typeof payload.speech_score === 'number'
            ? ' (speech likelihood ' + Math.round(payload.speech_score * 100) + '%)' : '';
          const state = document.getElementById('live-state');
          if (state) state.textContent = 'Audio received, no speech detected' + score + ' — still recording';
        }
      },
      pausing: () => {
        const state = document.getElementById('live-state');
        if (state) state.textContent = 'Finishing the current segment…';
        clearLiveVu();
      },
      resuming: () => {
        const state = document.getElementById('live-state');
        if (state) state.textContent = 'Reconnecting the microphone…';
      },
      level: (v) => setLiveVu(v),
      stopped: () => { onLiveCaptureStopped(id); },
      silent: (err) => {
        // The socket is open and the recorder looks live, but nothing has been
        // produced. Say so: this state is otherwise indistinguishable from "no
        // one has spoken yet", and the cause is usually a suspended audio context.
        toast('⚠️ ' + (err && err.message ? err.message : 'No microphone audio is being sent'));
      },
      closed: (info) => {
        if (info && info.code === 4409) asrTokenSet = false;
        if (info && info.reason && info.code && info.code !== 1000 && info.code !== 1001 && info.code !== 1005) {
          toast('⚠️ ' + info.reason);
        }
        onLiveCaptureStopped(id);
      },
      error: (err) => {
        toast('⚠️ ' + (err && err.message ? err.message : 'Live transcription failed'));
        onLiveCaptureStopped(id);
      },
    };
    try {
      const startedAttempt = await LiveCapture.start(id, handlers);
      if (startToken !== liveStartToken &&
          LiveCapture._startAttempt === startedAttempt) {
        // Stop was pressed while the microphone or the socket was still
        // opening. The capture that just landed is not one the user asked
        // for, and leaving it running would put the panel back into Recording
        // with a Stop they already pressed.
        await LiveCapture.stop(true);
      }
    } catch (e) {
      if (startToken === liveStartToken) {
        liveRecording = false;
        livePaused = false;
        renderLiveControls(liveDetail.transcription);
      }
    }
  }

  function cancelLiveStopRefresh() {
    liveStopRefreshToken += 1;
    if (liveStopRefreshTimer !== null) {
      clearTimeout(liveStopRefreshTimer);
      liveStopRefreshTimer = null;
    }
  }

  async function onLiveCaptureStopped(id) {
    const wasRecording = liveRecording;
    liveRecording = false;
    livePaused = false;
    clearLiveVu();
    // The socket is gone but the server is still draining its writer and the
    // ASR tail, so the gate is not free yet. Ask it instead of assuming.
    if (wasRecording) liveGatePending = true;
    renderLiveControls(liveDetail && liveDetail.transcription);
    if (!wasRecording) return;
    cancelLiveStopRefresh();
    const stopToken = liveStopRefreshToken;
    const stopSelectionToken = liveSelectionToken;
    const stopIsStale = () => (
      stopToken !== liveStopRefreshToken ||
      stopSelectionToken !== liveSelectionToken ||
      !!livePendingSelection ||
      activeLiveTranscriptionId !== id
    );
    const abandonIfStale = () => {
      if (stopToken !== liveStopRefreshToken) return true;
      if (stopSelectionToken !== liveSelectionToken ||
          livePendingSelection ||
          activeLiveTranscriptionId !== id) {
        liveGatePending = false;
        renderLiveControls(liveDetail && liveDetail.transcription);
        return true;
      }
      return false;
    };
    // The server drains its segment writer and ASR tail on stop; give it a
    // beat before the first read, then wait (SSE-driven) for the gate release
    // and read again so the final segments and `paused` label land together.
    // `staleIf` covers both detail opens and loadLive's list/internal detail
    // read, so a response landing after a switch or restart cannot overwrite
    // the newer selection while this refresh was awaiting it.
    liveStopRefreshTimer = setTimeout(async () => {
      liveStopRefreshTimer = null;
      if (abandonIfStale()) return;
      await openLiveTranscription(id, {
        force: true, silent: true, background: true, staleIf: stopIsStale,
      });
      if (abandonIfStale()) return;
      await loadLive({force: true, staleIf: stopIsStale});
      if (abandonIfStale()) return;
      await awaitLiveGate(id, LIVE_STOP_GATE_WAIT_MS);
      if (abandonIfStale()) return;
      await openLiveTranscription(id, {
        force: true, silent: true, background: true, staleIf: stopIsStale,
      });
      if (abandonIfStale()) return;
      await loadLive({force: true, staleIf: stopIsStale});
    }, LIVE_STOP_REFRESH_DELAY_MS);
  }

  async function pauseLiveRecording() {
    if (!liveRecording) { await summarizeLive(); return; }
    if (livePaused) { await summarizeLive(); return; }
    livePaused = true;
    liveGatePending = true;
    // A new gate cycle: the release we remembered belongs to the previous one.
    liveGateReleased = null;
    renderLiveControls(liveDetail && liveDetail.transcription);
    const state = document.getElementById('live-state');
    if (state) state.textContent = 'Finishing the current segment…';
    if (!LiveCapture.pause()) {
      livePaused = false;
      liveGatePending = false;
      await summarizeLive();
    }
  }

  function resumeLiveRecording() {
    if (!liveRecording) return;
    if (LiveCapture.resume()) {
      livePaused = false;
      renderLiveControls(liveDetail && liveDetail.transcription);
    }
  }

  async function stopLiveRecording() {
    if (!liveRecording) return;
    // Invalidate a start that is still in flight: it must not set the panel
    // back to Recording when it lands after this click.
    liveStartToken += 1;
    // The gate is about to close and reopen; the remembered release is stale.
    liveGateReleased = null;
    const state = document.getElementById('live-state');
    if (state) state.textContent = 'Saving the final segments…';
    // LiveCapture.stop() emits `stopped` synchronously after teardown, and
    // onLiveCaptureStopped refreshes the transcript after the server has had
    // time to drain its writer. Clearing the flags here would enable Start
    // while the server socket is still open, which it refuses with 4502.
    try {
      await LiveCapture.stop();
    } catch (e) {
      console.warn('LiveCapture.stop failed', e);
    }
    // `stop()` announces `stopped` only when it believed the capture was
    // active. When it was not -- a start still waiting for the microphone, or
    // a socket the server already closed -- nothing else would ever clear the
    // flag, and the panel would keep saying Recording with a Stop button that
    // does nothing.
    if (liveRecording) onLiveCaptureStopped(activeLiveTranscriptionId);
  }

  async function deleteLiveTranscription() {
    if (!liveDetail || !liveDetail.transcription) return;
    if (liveRecording) { toast('⚠️ Stop the recording before deleting it'); return; }
    const t = liveDetail.transcription;
    if (t.controlledElsewhere) {
      toast('⚠️ This recording is active in another browser — control it there');
      return;
    }
    if (t.liveActive) {
      toast('⚠️ This recording is still open in another tab — control it there');
      return;
    }
    if (!confirm('Delete “' + (t.name || 'this recording') + '” and its running note? The transcript segments are removed and this cannot be undone.')) return;
    try {
      await api.delete('live/transcriptions/' + encodeURIComponent(t.id) + '?delete_note=1');
      activeLiveTranscriptionId = null;
      liveDetail = null;
      liveJob = null;
      liveLoaded = false;
      liveSessions = liveSessions.filter(x => x.id !== t.id);
      renderLive();
      await loadLive({force: true});
      toast('Recording deleted');
    } catch (e) {
      toastApiError(e, 'Could not delete the recording');
    }
  }

  function switchLiveTab(tab, opts) {
    if (LIVE_TABS.indexOf(tab) === -1) {
      console.warn('Unknown live sub-tab "' + tab + '"; falling back to transcription');
      tab = 'transcription';
    }
    liveTab = tab;
    document.querySelectorAll('.live-panel').forEach(p => p.classList.remove('active'));
    const panel = document.getElementById('live-pane-' + tab);
    if (panel) panel.classList.add('active');
    document.querySelectorAll('.mode-toggle button[id^="live-tab-"]').forEach(b => b.classList.remove('active'));
    const btn = document.getElementById('live-tab-' + tab);
    if (btn) btn.classList.add('active');
    if (!(opts && opts.silent)) saveSessionState();
    if (!(opts && (opts.silent || opts.history === false))) pushViewHistory();
  }

  // Live transcription key (Setup page)
  //
  // The plaintext is write-only: GET returns {set, hint} and the input is
  // deliberately never populated from the server. The Save button validates
  // the key against asr-mcp before storing it, so "saved" means "accepted".
  let asrTokenLoaded = false;
  let asrTokenInFlight = null;
  // Read by the Live notes tab: Start must be disabled before a key exists,
  // and the Setup card is the only place it can be added.
  let asrTokenSet = false;

  async function fetchAsrToken() {
    try {
      const data = await api.get('settings/asr-token');
      asrTokenLoaded = true;
      renderAsrToken(data || {});
    } catch (e) {
      asrTokenLoaded = false;
      const el = document.getElementById('asr-token-state');
      if (el) el.textContent = 'Could not load the saved key' + (e && e.status ? ' (' + e.status + ')' : '') + '.';
    }
  }

  /* ── Skills directory ──────────────────────────────────────────────────
     The catalogue is read by the server from skills/, so this list and the
     MCP `find_skills` tool can never disagree about what exists. It is
     fetched once per page load; a failure is stated rather than leaving a
     spinner, because the skills are still reachable by an MCP client. */
  async function loadSkills() {
    const box = document.getElementById('skills-list');
    if (!box) return;
    if (box.dataset.loaded) return;
    try {
      const data = await api.get('skills');
      box.dataset.loaded = '1';
      renderSkills((data && data.skills) || []);
    } catch (e) {
      box.textContent = 'Skills could not be loaded. They are still available to MCP clients.';
    }
  }

  function renderSkills(list) {
    const box = document.getElementById('skills-list');
    if (!box) return;
    if (!list.length) { box.textContent = 'No skills found in the skills/ directory.'; return; }
    box.innerHTML = '<ul style="list-style:none;margin:0;padding:0;">' + list.map(s =>
      `<li style="padding:.45rem 0;border-bottom:1px solid var(--border);">`
      + `<strong>${escHtml(s.name)}</strong>`
      + `<div style="font-size:.78rem;color:var(--muted);margin-top:.15rem;">${escHtml(s.description || '')}</div>`
      + `</li>`).join('') + '</ul>';
  }

  function loadAsrToken(opts) {
    const force = !!(opts && opts.force);
    if (asrTokenInFlight) return asrTokenInFlight;
    if (asrTokenLoaded && !force) return Promise.resolve();
    asrTokenInFlight = fetchAsrToken().finally(() => { asrTokenInFlight = null; });
    return asrTokenInFlight;
  }

  function renderAsrToken(data) {
    const state = document.getElementById('asr-token-state');
    const hint = document.getElementById('asr-token-hint');
    const test = document.getElementById('asr-token-test');
    const clear = document.getElementById('asr-token-clear');
    const input = document.getElementById('asr-token-input');
    const set = !!data.set;
    asrTokenSet = set;
    if (state) {
      state.textContent = set
        ? 'A key is saved (' + (data.hint || 'hidden') + '…). Recording can start.'
        : 'No key saved. Recording is disabled until you add one.';
      state.style.color = set ? 'var(--success)' : 'var(--danger)';
    }
    if (hint) hint.style.display = set ? 'none' : 'block';
    if (test) test.disabled = !set;
    if (clear) clear.disabled = !set;
    if (input) input.placeholder = set ? 'Replace the saved key…' : 'asr-mcp API key';
    // The Live tab may already be rendered behind this save (Setup and Live
    // are different pages, but the flag is global), and Start is gated on it.
    if (liveDetail && liveDetail.transcription) renderLiveControls(liveDetail.transcription);
  }

  async function saveAsrToken() {
    const input = document.getElementById('asr-token-input');
    const btn = document.getElementById('asr-token-save');
    const token = input ? input.value.trim() : '';
    if (!token) { toast('⚠️ Paste an asr-mcp API key first'); return; }
    try {
      if (btn) btn.disabled = true;
      const data = await api.put('settings/asr-token', { token: token });
      if (input) input.value = '';
      renderAsrToken(data || {});
      liveLanguagesLoaded = false;
      loadLiveLanguages(true);
      toast('✅ Key saved — live transcription is ready');
    } catch (e) {
      if (e && e.status === 400) {
        toastApiError(e, 'asr-mcp rejected that key');
      } else if (e && e.status === 503) {
        toastApiError(e, 'Could not reach asr-mcp to check the key');
      } else {
        toastApiError(e, 'Could not save the key');
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function testAsrToken() {
    const btn = document.getElementById('asr-token-test');
    try {
      if (btn) btn.disabled = true;
      const data = await api.post('settings/asr-token/test', {});
      const status = data && data.status;
      if (status === 'accepted') toast('✅ asr-mcp accepted the saved key');
      else if (status === 'rejected') toast('❌ asr-mcp rejected the saved key — save a new one');
      else toast('⚠️ Could not reach asr-mcp — check MEM_ASR_WS_URL and that it is running');
    } catch (e) {
      toastApiError(e, 'Could not test the saved key');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function clearAsrToken() {
    if (!confirm('Clear the saved asr-mcp key? Recording will be disabled until you save another.')) return;
    try {
      await api.delete('settings/asr-token');
      renderAsrToken({ set: false });
      toast('Key cleared');
    } catch (e) {
      toastApiError(e, 'Could not clear the key');
    }
  }

  // Access keys (Setup page)
  //
  // Loaded the same way as savepoints: once per visit, deduped, forced on
  // refresh or after a mutation. renderPSKs() is a pure renderer for the same
  // reason renderBackupStatus() is — a render that refetches its own input is
  // a request loop.
  // ---------------------------------------------------------------------
