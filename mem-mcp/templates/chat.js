/**
 * Chat with your data - dashboard behaviour.
 *
 * This file is served raw by GET /api/chat/app.js: it never goes through
 * Jinja, so it cannot see the dashboard's inline globals (escHtml, api, ...)
 * and every URL must be built from window.CHAT_CFG.base, which chat_tab.html
 * sets to the deployment's BASE_URL. The shared globals are `marked`, the
 * Markdown renderer the dashboard already loads from its CDN, and `DOMPurify`,
 * which sanitises the rendered HTML - assistant Markdown can quote tool results
 * from records shared by another user, so it is never trusted as raw HTML.
 *
 * Conversations and the toolbar preferences live in localStorage, keyed by
 * the signed-in user so two people sharing one browser do not share chats.
 * The server owns scope: this file only sends the selected client/context ids.
 */
(function () {
  "use strict";

  const CFG = window.CHAT_CFG || {base: ""};

  let user = "";
  let models = [];
  let clients = [];
  let conversations = [];
  let active = null;          // the open conversation object, or null
  let running = null;        // {jobId, source, placeholder, kind} while a job runs
  let startersEl = null;
  let contextLimit = 0;      // the chat window, from GET /api/chat/models
  let overheadTokens = 0;    // system prompt + tool schemas, estimated server-side
  let lastUsage = null;      // the last reply's real counts, from a usage event

  // ── helpers ────────────────────────────────────────────────────────────

  function chatEsc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  async function chatApi(path, options) {
    const init = Object.assign({credentials: "same-origin"}, options || {});
    const response = await fetch(CFG.base + "/api/" + path, init);
    if (!response.ok) {
      let detail = "";
      try {
        const body = await response.clone().json();
        detail = (body && body.detail) || "";
      } catch (_) { /* not JSON: the status is all we have */ }
      throw new Error(detail || ("HTTP " + response.status));
    }
    return response.json();
  }

  function chatStorageKey(kind) {
    return "memvault.chat." + kind + "." + (user || "anonymous");
  }

  function loadStored(kind, fallback) {
    try {
      const raw = localStorage.getItem(chatStorageKey(kind));
      return raw ? JSON.parse(raw) : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function saveStored(kind, value) {
    try {
      localStorage.setItem(chatStorageKey(kind), JSON.stringify(value));
    } catch (_) { /* storage full or disabled: the chat still works this tab */ }
  }

  function saveConversations() {
    saveStored("conversations", conversations);
  }

  function savePrefs() {
    saveStored("prefs", {
      model: el("chat-model").value,
      clientId: el("chat-client").value,
      contextId: el("chat-context").value,
    });
  }

  function el(id) {
    return document.getElementById(id);
  }

  function newConversationId() {
    return Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
  }

  function localIsoString(date) {
    const pad = (n) => String(Math.floor(Math.abs(n))).padStart(2, "0");
    const offset = -date.getTimezoneOffset();
    const base = new Date(date.getTime() - date.getTimezoneOffset() * 60000)
      .toISOString().slice(0, 19);
    return base + (offset >= 0 ? "+" : "-") + pad(offset / 60) + ":" + pad(offset % 60);
  }

  function conversationTitle(message) {
    const text = String(message || "").replace(/\s+/g, " ").trim();
    return text.length > 40 ? text.slice(0, 40) + "…" : (text || "New chat");
  }

  // ── toolbar ────────────────────────────────────────────────────────────

  function fillClientSelect() {
    const select = el("chat-client");
    const current = select.value;
    select.innerHTML = '<option value="">All clients</option>' + clients.map(c =>
      '<option value="' + chatEsc(c.id) + '">' + chatEsc(c.name) + "</option>").join("");
    select.value = current;
  }

  function fillContextSelect() {
    const clientSel = el("chat-client");
    const select = el("chat-context");
    const client = clients.find(c => c.id === clientSel.value);
    const contexts = (client && client.contexts) || [];
    const current = select.value;
    select.innerHTML = '<option value="">All projects</option>' + contexts.map(c =>
      '<option value="' + chatEsc(c.id) + '">' + chatEsc(c.name) + "</option>").join("");
    select.value = contexts.some(c => c.id === current) ? current : "";
  }

  function onToolbarChange() {
    savePrefs();
    if (active) {
      active.model = el("chat-model").value;
      active.scope = {clientId: el("chat-client").value, contextId: el("chat-context").value};
      active.updatedAt = Date.now();
      saveConversations();
    }
  }

  // ── rendering ──────────────────────────────────────────────────────────

  function renderMarkdown(text) {
    // Without both libraries there is no safe rendering path: escape instead.
    if (window.marked && window.DOMPurify) {
      return DOMPurify.sanitize(marked.parse(text));
    }
    return "<p>" + chatEsc(text) + "</p>";
  }

  function stepArgsPreview(args) {
    // The call's arguments at a glance: short key=value pairs, cut at ~60
    // chars so the toggle stays one line. The full args are in the body.
    if (!args || typeof args !== "object") return "";
    const pairs = Object.keys(args).map((key) => {
      const value = args[key];
      const text = value == null ? ""
        : (typeof value === "object" ? JSON.stringify(value) : String(value));
      return key + "=" + text;
    });
    if (!pairs.length) return "";
    let preview = " " + pairs.join(" ");
    if (preview.length > 60) preview = preview.slice(0, 57) + "…";
    return chatEsc(preview);
  }

  function chatStepBody(step) {
    // Arguments and the result in one block: the tool call is only
    // understandable when you can see both. The arguments stay JSON (a
    // fixed shape), but the result is Markdown from the tool, so it renders
    // through the same sanitising path as assistant text.
    return '<pre class="chat-step-args">' +
      chatEsc(JSON.stringify(step.args || {}, null, 2)) + "</pre>" +
      '<div class="markdown-body">' +
      renderMarkdown(String(step.result == null ? "" : step.result)) + "</div>";
  }

  function renderMessage(message, index) {
    if (message.role === "user") {
      return '<div class="chat-msg chat-msg-user">' + chatEsc(message.content) + "</div>";
    }
    if (message.role === "compact") {
      return '<div class="chat-compact"><div class="chat-compact-head">⌁ Compacted</div>' +
        '<div class="markdown-body">' + renderMarkdown(message.content) + "</div></div>";
    }
    if (message.role === "system") {
      return '<div class="chat-system">' + chatEsc(message.content) + "</div>";
    }
    // Steps are an explicit toggle, not a native details element: the message
    // list is re-rendered on every stream event, and a native twisty would
    // collapse each time. The open flag lives on the step object (and so in
    // localStorage) and the click handler flips it in place.
    const steps = (message.steps || []).map((step, stepIndex) =>
      '<div class="chat-step' + (step.open ? " open" : "") + '">' +
      '<button type="button" class="chat-step-toggle" data-step="' + stepIndex + '" aria-expanded="' + (!!step.open) + '">🔧 ' +
      chatEsc(step.tool) + stepArgsPreview(step.args) + "</button>" +
      '<div class="chat-step-body"' + (step.open ? "" : " hidden") + ">" +
      chatStepBody(step) + "</div></div>").join("");
    let body = "";
    if (message.content) {
      body = renderMarkdown(message.content);
    } else if (running && running.placeholder === message) {
      body = '<div class="chat-thinking">Thinking…</div>';
    }
    return '<div class="chat-msg chat-msg-assistant" data-message="' + index +
      '"><div class="markdown-body">' + body + "</div>" + steps + "</div>";
  }

  function lastMarkerIndex(messages) {
    // Everything before the last compact marker was summarised and is no
    // longer sent, so the meter and the history both start there.
    for (let i = (messages || []).length - 1; i >= 0; i -= 1) {
      if (messages[i] && messages[i].role === "compact") return i;
    }
    return 0;
  }

  function contextChars() {
    const marker = lastMarkerIndex(active ? active.messages : []);
    let chars = 0;
    (active ? active.messages : []).slice(marker).forEach((m) => {
      chars += (m.content || "").length + JSON.stringify(m.steps || []).length;
    });
    return chars;
  }

  function fmtTokens(n) { return n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n); }

  function renderContextMeter() {
    const value = el("chat-context-value");
    if (!value) return;
    const estimate = overheadTokens + Math.ceil(contextChars() / 3);
    value.textContent = contextLimit
      ? "~" + fmtTokens(estimate) + " / " + fmtTokens(contextLimit) + " tokens"
      : "-";
    const fill = el("chat-context-fill");
    if (fill) {
      const pct = contextLimit ? Math.min(100, Math.round((estimate / contextLimit) * 100)) : 0;
      fill.style.width = pct + "%";
      fill.classList.toggle("warn", pct >= 80);
    }
    const last = el("chat-context-last");
    if (last) {
      last.textContent = lastUsage && (lastUsage.prompt_tokens != null || lastUsage.answer_tokens != null)
        ? "last: " + fmtTokens(lastUsage.prompt_tokens || 0) + " in / " + (lastUsage.answer_tokens || 0) + " out"
        : "";
    }
  }

  function followDocument(box) {
    // On a phone the messages pane is released to its content height and
    // the document scrolls instead, so following the stream means scrolling
    // the page - under the same rule: only when the reader is at its bottom.
    if (box.scrollHeight > box.clientHeight + 1) return;
    const doc = document.scrollingElement || document.documentElement;
    if (doc.scrollHeight - window.scrollY - window.innerHeight < 80) {
      window.scrollTo(0, doc.scrollHeight);
    }
  }

  function chatRenderMessages() {
    const box = el("chat-messages");
    if (!box) return;
    renderContextMeter();
    const compact = el("chat-compact");
    if (compact) {
      // Disabled while a job runs, with no open conversation, or with nothing
      // to compact - the click guard repeats these checks.
      compact.disabled = !!running || !active || !models.length ||
        !(active.messages || []).some(m => m.content);
    }
    const messages = active ? active.messages : [];
    // Follow the stream only when the reader is already at the bottom; a
    // re-render must not yank them away from an older step they opened.
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.innerHTML = "";
    if (!messages.length) {
      if (startersEl) box.appendChild(startersEl);
      return;
    }
    box.innerHTML = messages.map((message, index) => renderMessage(message, index)).join("");
    if (atBottom) {
      box.scrollTop = box.scrollHeight;
      followDocument(box);
    }
  }

  function renderConversations() {
    const box = el("chat-conversations");
    if (!box) return;
    const sorted = conversations.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    box.innerHTML = sorted.map(c =>
      '<div class="chat-conv' + (active && active.id === c.id ? " active" : "") +
      '" data-conv="' + chatEsc(c.id) + '">' +
      '<span class="chat-conv-title">' + chatEsc(c.title || "New chat") + "</span>" +
      '<button type="button" class="chat-conv-delete" data-delete="' + chatEsc(c.id) +
      '" title="Delete conversation">🗑</button></div>').join("");
  }

  function setComposerBusy(busy) {
    const send = el("chat-send");
    const stop = el("chat-stop");
    if (send) send.disabled = busy || !models.length;
    if (stop) {
      // Stop only exists once the server has given the run a job id.
      stop.hidden = !busy || !running || !running.jobId;
      if (!busy) stop.disabled = false;
    }
  }

  // ── conversations ─────────────────────────────────────────────────────

  function newChat() {
    active = null;
    chatRenderMessages();
    renderConversations();
  }

  function openConversation(id) {
    const conversation = conversations.find(c => c.id === id);
    if (!conversation) return;
    active = conversation;
    if (active.model) {
      const known = Array.from(el("chat-model").options).some(o => o.value === active.model);
      if (known) el("chat-model").value = active.model;
    }
    el("chat-client").value = (active.scope && active.scope.clientId) || "";
    fillContextSelect();
    el("chat-context").value = (active.scope && active.scope.contextId) || "";
    savePrefs();
    chatRenderMessages();
    renderConversations();
  }

  function deleteConversation(id) {
    if (!window.confirm("Delete this conversation?")) return;
    conversations = conversations.filter(c => c.id !== id);
    if (active && active.id === id) active = null;
    saveConversations();
    chatRenderMessages();
    renderConversations();
  }

  // ── sending and the job stream ────────────────────────────────────────

  function conversationOf(placeholder) {
    // The user may switch conversations while a job streams, so the
    // placeholder's owner is looked up by membership, not assumed to be the
    // one on screen.
    if (!placeholder) return active;
    return conversations.find(c => c.messages.indexOf(placeholder) !== -1) || active;
  }

  function finishRun(note) {
    if (!running) return;
    const {source, placeholder, kind} = running;
    running = null;
    if (source) { try { source.close(); } catch (_) { /* already closed */ } }
    const conversation = conversationOf(placeholder);
    if (conversation) {
      if (note) conversation.messages.push({role: "system", content: note, steps: []});
      // A blocked or failed job leaves an empty placeholder behind; drop it
      // rather than render an assistant bubble with nothing in it. A compact
      // that never produced its summary is dropped too: the summary turns the
      // placeholder into a marker, so a compact placeholder that is still not
      // one at the end is a failed compaction, and keeping it would leave a
      // stale "Compacting…" line in the window.
      const compactFailed = kind === "compact" && placeholder && placeholder.role !== "compact";
      if (compactFailed || (placeholder && !placeholder.content && !(placeholder.steps || []).length)) {
        conversation.messages = conversation.messages.filter(m => m !== placeholder);
      }
      conversation.updatedAt = Date.now();
      saveConversations();
    }
    setComposerBusy(false);
    chatRenderMessages();
    renderConversations();
  }

  function handleEvent(data, placeholder) {
    if (!data || !data.type) return;
    if (data.type === "compact-progress") {
      placeholder.content = "Compacting… (" + data.part + "/" + data.parts + ")";
      chatRenderMessages();
      return;
    }
    if (data.type === "summary") {
      // The summary replaces the pending line with the marker the history
      // builder and the meter both slice at.
      placeholder.role = "compact";
      placeholder.content = data.markdown || "";
      placeholder.at = Date.now();
      const conversation = conversationOf(placeholder);
      if (conversation) {
        // The clock line changes only at compaction: re-prime it here and
        // leave it byte-identical for every later turn.
        conversation.primedAt = localIsoString(new Date());
        conversation.updatedAt = Date.now();
        saveConversations();
      }
      chatRenderMessages();
      renderContextMeter();
      return;
    }
    if (data.type === "usage") {
      lastUsage = data;
      renderContextMeter();
      return;
    }
    if (data.type === "step") {
      placeholder.steps.push({tool: data.tool, args: data.args, result: data.result, open: false});
      chatRenderMessages();
      return;
    }
    if (data.type === "answer") {
      placeholder.content = data.markdown || "";
      const conversation = conversationOf(placeholder);
      if (conversation) conversation.updatedAt = Date.now();
      saveConversations();
      chatRenderMessages();
      return;
    }
    if (data.type === "blocked" || data.type === "error") {
      finishRun(data.message || (data.type === "blocked" ? "Chat is blocked right now." : "Something went wrong."));
      return;
    }
    if (data.type === "done") {
      finishRun(null);
    }
  }

  function startStream(jobId, placeholder) {
    // Preserve the kind reserved by the caller (chatSend/compactConversation):
    // finishRun needs it after this overwrites `running`.
    const kind = running ? running.kind : "chat";
    const source = new EventSource(CFG.base + "/api/chat/jobs/" + encodeURIComponent(jobId) + "/events");
    running = {jobId: jobId, source: source, placeholder: placeholder, kind: kind};
    setComposerBusy(true);  // the job id exists now, so Stop can be shown
    source.onmessage = (event) => {
      let data = null;
      try { data = JSON.parse(event.data); } catch (_) { return; }
      if (running && running.source === source) handleEvent(data, placeholder);
    };
    source.onerror = () => {
      // EventSource retries on its own; a chat answer is not worth a
      // reconnect storm, so one drop ends the run with a visible note.
      if (running && running.source === source) finishRun("The answer stream was interrupted.");
    };
  }

  async function chatSend() {
    if (running || !models.length) return;
    const input = el("chat-input");
    const message = input.value.trim();
    if (!message) return;

    if (!active) {
      active = {
        id: newConversationId(),
        title: conversationTitle(message),
        updatedAt: Date.now(),
        primedAt: localIsoString(new Date()),
        model: el("chat-model").value,
        scope: {clientId: el("chat-client").value, contextId: el("chat-context").value},
        messages: [],
      };
      conversations.push(active);
    }

    // The server appends this to the system prompt verbatim so the prompt
    // prefix stays byte-stable between turns; it only changes at compaction.
    if (!active.primedAt) {
      active.primedAt = localIsoString(new Date(active.updatedAt || Date.now()));
    }

    // The server owns the history budget: it sanitises, caps and folds the
    // tool rounds, so the browser sends everything and slices nothing. Compact
    // markers go as they are (content only): the server slices at the last one
    // and turns it into the context turn.
    const history = active.messages
      .filter(m => m.role === "compact" || ((m.role === "user" || m.role === "assistant") && m.content))
      .map(m => m.role === "compact"
        ? {role: "compact", content: m.content}
        : {
            role: m.role,
            content: m.content,
            steps: (m.steps || []).map(s => ({tool: s.tool, result: s.result})),
          });

    active.messages.push({role: "user", content: message, steps: []});
    const placeholder = {role: "assistant", content: "", steps: []};
    active.messages.push(placeholder);
    active.model = el("chat-model").value;
    active.scope = {clientId: el("chat-client").value, contextId: el("chat-context").value};
    active.updatedAt = Date.now();

    input.value = "";
    autoGrow(input);
    // Reserve the run before the POST resolves so a second Enter cannot
    // start a parallel job; jobId is filled in when the server answers.
    const conversation = active;
    running = {jobId: "", source: null, placeholder: placeholder, kind: "chat"};
    setComposerBusy(true);
    chatRenderMessages();
    renderConversations();
    saveConversations();

    try {
      const data = await chatApi("chat/messages", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          message: message,
          preset: conversation.model,
          clientId: conversation.scope.clientId || null,
          contextId: conversation.scope.contextId || null,
          history: history,
          contextTime: conversation.primedAt,
        }),
      });
      startStream(data.jobId, placeholder);
    } catch (err) {
      running = null;
      conversation.messages = conversation.messages.filter(m => m !== placeholder);
      conversation.messages.push({role: "system", content: "Could not send: " + ((err && err.message) || err), steps: []});
      saveConversations();
      setComposerBusy(false);
      chatRenderMessages();
      renderConversations();
    }
  }

  async function compactConversation() {
    if (running || !active) return;
    const conversation = active;
    const pending = {role: "system", content: "Compacting…", steps: []};
    conversation.messages.push(pending);
    // Reserve the run like chatSend does; the kind is what lets finishRun
    // drop the pending line when no summary ever arrives (error or stop).
    running = {jobId: "", source: null, placeholder: pending, kind: "compact"};
    setComposerBusy(true);
    chatRenderMessages();
    renderConversations();
    saveConversations();
    try {
      const data = await chatApi("chat/compact", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          preset: conversation.model || el("chat-model").value,
          // The server slices at the last compact marker itself, so the whole
          // stored conversation goes - marker included - and the summary is
          // never cut or sent twice.
          messages: conversation.messages
            .filter(m => m !== pending)
            .map(m => ({
              role: m.role,
              content: m.content,
              steps: (m.steps || []).map(s => ({tool: s.tool, result: s.result})),
            })),
        }),
      });
      startStream(data.jobId, pending);
    } catch (err) {
      finishRun("Could not compact: " + ((err && err.message) || err));
    }
  }

  async function stopRun() {
    if (!running || !running.jobId) return;
    const jobId = running.jobId;
    const stop = el("chat-stop");
    if (stop) stop.disabled = true;
    try {
      await chatApi("chat/jobs/" + encodeURIComponent(jobId) + "/cancel", {method: "POST"});
    } catch (_) {
      // The run is still going: its stream's error/done events end it, and the
      // done path is the only place that re-enables the composer.
    }
  }

  function autoGrow(input) {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
  }

  // ── init ──────────────────────────────────────────────────────────────

  async function chatInit() {
    if (!el("page-chat")) return;

    try {
      const who = await chatApi("whoami");
      user = who.user || "";
    } catch (_) { user = ""; }

    const stored = loadStored("conversations", []);
    conversations = Array.isArray(stored) ? stored : [];
    const prefs = loadStored("prefs", {}) || {};

    try {
      const data = await chatApi("chat/models");
      models = (data && data.models) || [];
      contextLimit = (data && data.contextTokens) || 0;
      overheadTokens = (data && data.overheadTokens) || 0;
    } catch (_) { models = []; }

    try {
      const list = await chatApi("clients");
      clients = Array.isArray(list) ? list : [];
    } catch (_) { clients = []; }

    const modelSel = el("chat-model");
    modelSel.innerHTML = models.map(m =>
      '<option value="' + chatEsc(m.id) + '">' + chatEsc(m.label) + "</option>").join("");
    if (!models.length) {
      modelSel.innerHTML = '<option value="">No model configured</option>';
      el("chat-input").disabled = true;
      el("chat-input").placeholder = "No chat model is configured on this server.";
    } else {
      modelSel.value = models.some(m => m.id === prefs.model)
        ? prefs.model
        : (models.some(m => m.id === "small") ? "small" : models[0].id);
    }

    fillClientSelect();
    el("chat-client").value = clients.some(c => c.id === prefs.clientId) ? prefs.clientId : "";
    fillContextSelect();
    const contextOptions = Array.from(el("chat-context").options).map(o => o.value);
    el("chat-context").value = contextOptions.includes(prefs.contextId) ? prefs.contextId : "";

    startersEl = el("chat-starters");
    if (startersEl) {
      startersEl.addEventListener("click", (event) => {
        const button = event.target.closest("[data-starter]");
        if (!button) return;
        const input = el("chat-input");
        input.value = button.dataset.starter;
        input.focus();
        autoGrow(input);
      });
    }

    el("chat-composer").addEventListener("submit", (event) => {
      event.preventDefault();
      chatSend();
    });
    el("chat-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        chatSend();
      }
    });
    el("chat-input").addEventListener("input", (event) => autoGrow(event.target));
    el("chat-stop").addEventListener("click", stopRun);
    el("chat-compact").addEventListener("click", compactConversation);
    el("chat-new").addEventListener("click", newChat);
    el("chat-model").addEventListener("change", onToolbarChange);
    el("chat-client").addEventListener("change", () => {
      fillContextSelect();
      onToolbarChange();
    });
    el("chat-context").addEventListener("change", onToolbarChange);
    el("chat-conversations").addEventListener("click", (event) => {
      const remove = event.target.closest("[data-delete]");
      if (remove) { deleteConversation(remove.dataset.delete); return; }
      const row = event.target.closest("[data-conv]");
      if (row) openConversation(row.dataset.conv);
    });
    el("chat-messages").addEventListener("click", (event) => {
      // Step twisties flip in place: no re-render, so nothing can collapse.
      // The flag is written back to localStorage so it survives a reload too.
      const toggle = event.target.closest(".chat-step-toggle");
      if (!toggle) return;
      const wrapper = toggle.closest("[data-message]");
      const message = wrapper && active ? active.messages[Number(wrapper.dataset.message)] : null;
      const step = message && (message.steps || [])[Number(toggle.dataset.step)];
      if (!step) return;
      step.open = !step.open;
      toggle.setAttribute("aria-expanded", String(!!step.open));
      const group = toggle.closest(".chat-step");
      if (group) group.classList.toggle("open", !!step.open);
      const body = group && group.querySelector(".chat-step-body");
      if (body) body.hidden = !step.open;
      saveConversations();
    });

    setComposerBusy(false);
    renderConversations();
    chatRenderMessages();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", chatInit);
  } else {
    chatInit();
  }
})();
