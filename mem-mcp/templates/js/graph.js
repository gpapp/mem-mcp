// graph.js - owns the graph tab: loadGraph, initNetwork, setGraphMode, destroyNetwork, rebuildNetwork, clearBuildGraph, updateBuildStatus, the right-click context menu (showContextMenu, hideContextMenu), the shared item-level hamburger menu (_hideItemMenu, showItemMenu), goToFact, addToBuildGraph, showOnMap, showAllConnected, showConnectionType, removeNodeFromBuild, truncateText, escHtml, graphScopeParams, graphScopeClientIds, nodeInCategory, graphPalette and applyGraphTheme.
// expects from core.js: api, toast, switchTab, saveSessionState, clientFilter, contextFilter, clientListCache, memories and the graph state (graphData, network, graphResizeObserver, graphLoadToken, graphLoaded, isBuildMode, buildGraphNodes, buildGraphEdges, activeGraphCategories, graphRawLabelById); jumpToMemory, graphLeftFocusOffset, openInGraph, hideGraphItemPanel and showGraphItemPanel come from fact_pane.js, and selectDiaryEntry from diary.js - all only read at runtime.
// load-time rule: this file declares functions and four top-level let bindings (contextMenu, currentContextNodeData, _itemMenu, graphThemeWired) only - nothing executes at load time, so no binding here may be read before core.js init() runs at onload.

  // Declared at top of script to allow loadSessionState initialization

// The graph used to ignore the client/project selection entirely, so a scoped
// session still drew the whole vault. 'all' and 'active' are list-level
// shorthands, not node ids, so they must not be sent as one.
//
// 'unassigned' is a third shorthand, and it is sent as its own boolean rather
// than as a clientId: "no client" is not a node id, and inventing one would put
// a value on a parameter whose every other value is a real id.
function graphScopeParams() {
  const params = {};
  if (clientFilter === 'unassigned') params.unassigned = 1;
  else if (clientFilter && clientFilter !== 'all' && clientFilter !== 'active') params.clientId = clientFilter;
  if (contextFilter) params.contextId = contextFilter;
  return params;
}

// 'active' means "every client that is not archived", which is a node set the
// server cannot derive from a single id. Resolve it to real ids.
function graphScopeClientIds() {
  if (clientFilter === 'active') {
    return clientListCache.filter(c => c.active !== false && c.active !== 0).map(c => c.id);
  }
  // Under 'unassigned' there is no wanted-client set. Returning the sentinel
  // here would make the post-filter below look for a Client node with that id,
  // find nothing, and drop every record -- the opposite of the intent.
  if (clientFilter === 'unassigned') return [];
  if (clientFilter && clientFilter !== 'all') return [clientFilter];
  return [];
}

function nodeInCategory(n) {
  if (!activeGraphCategories || activeGraphCategories.size === 0) return true;
  if (n.label === 'Category') return activeGraphCategories.has(n.name);
  return activeGraphCategories.has(n.group);
}

// vis draws on a canvas, so it cannot resolve CSS variables: the palette has
// to be read out of the stylesheet and handed over as concrete colors. Read
// through getComputedStyle every time, never once at load -- dashboard.css
// redefines the tokens under [data-theme="dark"].
function graphPalette() {
  const css = getComputedStyle(document.documentElement);
  const token = (name) => css.getPropertyValue(name).trim();
  return {
    diaryBg: token('--graph-diary-bg'),
    diaryBorder: token('--graph-diary-border'),
    edge: token('--muted'),
    edgeHighlight: token('--primary'),
    label: token('--text'),
  };
}

  async function loadGraph() {
    const container = document.getElementById('graph-container');
    // Tear the previous graph down first, every time. A vis.Network owns its
    // canvas, its physics loop and its ResizeObserver until destroy() is called,
    // and the observer reads the *global* `network` — so an observer left behind
    // by the last load starts refitting this one. Six call sites reach
    // loadGraph, so a handful of reloads left a handful of observers, each of
    // which resized the canvas on every resize event; see initNetwork for how
    // that fed itself.
    destroyNetwork();
    const token = ++graphLoadToken;
    container.innerHTML = '<p class="empty">Loading graph...</p>';
    const palette = graphPalette();
    try {
      const data = await api.get('graph', graphScopeParams());
      // A newer load started while this one was waiting: it owns the container.
      if (token !== graphLoadToken) return;
      graphLoaded = true;


      container.innerHTML = '';

      let nodesToKeep = new Set();

      // 'active' spans several clients, which is not a single node id, so the
      // server cannot filter it. The scope edges are in the response, so resolve
      // it here: a record is in scope when it is joined to one of the wanted
      // client or context nodes. Direction-agnostic, because an edge is drawn
      // from either end depending on its arrow setting.
      //
      // This runs only for the list-level shorthands. A specific clientId is
      // now actually sent (api.get used to drop its params), so the server has
      // already filtered and applied the node cap to the scoped set -- without
      // that, the cap would be computed over the whole vault and the most
      // connected records could crowd out the ones the user asked for.
      const unassignedScope = clientFilter === 'unassigned';
      const wantedClients = new Set(graphScopeClientIds());
      const wantedContexts = new Set(contextFilter ? [contextFilter] : []);
      const labelById = {};
      for (const n of data.nodes) labelById[n.id] = n.label;
      graphRawLabelById = labelById;
      const scopeMembers = new Map();   // scope node id -> Set of record ids
      if (wantedClients.size || wantedContexts.size) {
        for (const e of data.edges) {
          for (const [a, b] of [[e.from, e.to], [e.to, e.from]]) {
            const la = labelById[a], lb = labelById[b];
            const wanted = (la === 'Client' && wantedClients.has(a))
                        || (la === 'Context' && wantedContexts.has(a));
            if (wanted && (lb === 'Fact' || lb === 'DiaryEntry')) {
              if (!scopeMembers.has(a)) scopeMembers.set(a, new Set());
              scopeMembers.get(a).add(b);
            }
          }
        }
      }
      const inSelectedScope = (n) => {
        if (n.label !== 'Fact' && n.label !== 'DiaryEntry') return true;
        if (unassignedScope) return true;   // the server filtered; see above
        if (!scopeMembers.size) return true;
        for (const ids of scopeMembers.values()) if (ids.has(n.id)) return true;
        return false;
      };

      const filteredDataNodes = data.nodes.filter(n => {
        if (n.label === 'Client') {
          if (wantedClients.size && !wantedClients.has(n.id)) return false;
          nodesToKeep.add(n.id);
          return true;
        }
        if (n.label === 'Context') {
          if (wantedContexts.size && !wantedContexts.has(n.id)) return false;
          nodesToKeep.add(n.id);
          return true;
        }
        if (!inSelectedScope(n)) return false;
        if (!nodeInCategory(n)) return false;
        nodesToKeep.add(n.id);
        return true;
      });

      graphData.nodes = new vis.DataSet(filteredDataNodes.map(n => ({
        id: n.id,
        label: n.label === 'Category' ? n.name : (n.label === 'DiaryEntry' ? n.name : truncateText(n.name, 20)),
        name: n.name,
        group: n.group,
        shape: n.label === 'Category' ? 'box' : (n.label === 'DiaryEntry' ? 'diamond' : 'dot'),
        size: n.label === 'Category' ? 20 : (n.label === 'DiaryEntry' ? 15 : 10),
        font: { size: 12, face: 'Inter', color: palette.label },
        color: n.label === 'DiaryEntry' ? { background: palette.diaryBg, border: palette.diaryBorder } : undefined
      })));

      const filteredEdges = data.edges.filter(e => nodesToKeep.has(e.from) && nodesToKeep.has(e.to));
      graphData.edges = new vis.DataSet(filteredEdges.map(e => ({
        from: e.from,
        to: e.to,
        label: e.label,
        font: { size: 10, align: 'middle', color: palette.label },
        arrows: 'to',
        color: { color: palette.edge, highlight: palette.edgeHighlight }
      })));


      if (isBuildMode && buildGraphNodes.size > 0) {
        // Built from the scoped + category-filtered set, not data.nodes raw, or
        // build mode would re-introduce every node the filters just removed.
        const filteredNodes = new vis.DataSet(
          filteredDataNodes.filter(n => buildGraphNodes.has(n.id)).map(n => ({
            id: n.id,
            label: n.label === 'Category' ? n.name : (n.label === 'DiaryEntry' ? n.name : truncateText(n.name, 20)),
            name: n.name,
            group: n.group,
            shape: n.label === 'Category' ? 'box' : (n.label === 'DiaryEntry' ? 'diamond' : 'dot'),
            size: n.label === 'Category' ? 20 : (n.label === 'DiaryEntry' ? 15 : 10),
            font: { size: 12, face: 'Inter', color: palette.label },
            color: n.label === 'DiaryEntry' ? { background: palette.diaryBg, border: palette.diaryBorder } : undefined
          }))
        );
        const filteredEdges = new vis.DataSet(
          data.edges.filter(e => {
            return buildGraphNodes.has(e.from) && buildGraphNodes.has(e.to);
          }).map(e => ({
            from: e.from,
            to: e.to,
            label: e.label,
            font: { size: 10, align: 'middle', color: palette.label },
            arrows: 'to',
            color: { color: palette.edge, highlight: palette.edgeHighlight }
          }))
        );
        initNetwork({ nodes: filteredNodes, edges: filteredEdges });
      } else if (isBuildMode && buildGraphNodes.size === 0) {
        const container = document.getElementById('graph-container');
        container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
      } else {
        initNetwork(graphData);
      }

      // The server caps the graph so vis.js is not handed thousands of nodes.
      // Saying so is the difference between "this is the graph" and "you are
      // looking at a fragment of it and did not know".
      const banner = document.getElementById('graph-truncation-note');
      if (banner) {
        if (data.truncated) {
          const shown = filteredDataNodes.length;
          banner.style.display = '';
          banner.innerHTML = 'Showing the <strong>' + shown + ' most connected</strong> of ' +
            (data.total || 0) + ' records in scope. Raise <code>MEM_GRAPH_MAX_NODES</code> ' +
            'or narrow the client / project / category filter to see more.';
        } else {
          banner.style.display = 'none';
          banner.innerHTML = '';
        }
      }
    } catch(e) {
      const container = document.getElementById('graph-container');
      container.innerHTML = '<p class="empty">⚠️ Error loading graph.</p>';
    }
  }

  function initNetwork(data) {
    const container = document.getElementById('graph-container');

    const options = {
      nodes: { borderWidth: 1, shadow: true },
      edges: { width: 1, smooth: { type: 'continuous' } },
      physics: {
        enabled: true,
        barnesHut: { gravitationalConstant: -2000, centralGravity: 0.3, springLength: 95 },
        stabilization: { iterations: 150 }
      },
      interaction: { hover: true, tooltipDelay: 200 }
    };

    network = new vis.Network(container, data, options);

    // The palette lives in the stylesheet, so a theme change has to repaint
    // this canvas. Registered once per page (see graphThemeWired).
    if (!graphThemeWired) {
      graphThemeWired = true;
      document.addEventListener('themechange', applyGraphTheme);
    }

    // Wait for physics to stabilize before allowing focus operations
    network.once('stabilizationIterationsDone', function() {
      network._stabilized = true;
    });

    // A plain click shows the read-only detail panel for the selected record.
    // No camera move here — that is focus()'s job (openInGraph / showOnMap);
    // double-click still navigates to the record.
    network.on("click", function (params) {
      if (params.nodes.length === 0) { hideGraphItemPanel(); return; }
      showGraphItemPanel(params.nodes[0]);
    });

    network.on("doubleClick", function (params) {
      if (params.nodes.length > 0) {
        const nodeId = params.nodes[0];
        let isDiary = false;
        if (graphData && graphData.nodes) {
          try {
            const nodeData = graphData.nodes.get(nodeId);
            if (nodeData && nodeData.label === 'DiaryEntry') isDiary = true;
          } catch(e) {}
        }

        if (isDiary) {
          _muteHistory(() => {
            switchTab('diary');
            selectDiaryEntry(nodeId);
          });
          pushViewHistory();
        } else {
          const m = memories.find(x => x.id === nodeId);
          if (m) {
            jumpToMemory(nodeId);
          }
        }
      }
    });

    network.on("oncontext", function (params) {
      params.event.preventDefault();
      params.event.stopPropagation();
      if (params.nodes.length === 0) return;
      const nodeId = params.nodes[0];

      // Use native event for positioning
      const nativeEvent = params.event.originalEvent || params.event;
      showContextMenu(nativeEvent, nodeId);
    });

    // `oncontext` is a right-click, which a phone has no way to produce.
    // vis fires `hold` on long-press for touch, so the build-graph menu is
    // otherwise unreachable without a mouse. Guarded on the pointer type so
    // a desktop long-press does not open it as well.
    network.on("hold", function (params) {
      const src = params.event && (params.event.originalEvent || params.event);
      const type = src && (src.pointerType || src.type || "");
      if (type !== "touch" && src && src.pointerType !== undefined) return;
      if (params.nodes.length === 0) return;
      const nativeEvent = src || { clientX: 0, clientY: 0 };
      showContextMenu(nativeEvent, params.nodes[0]);
    });

    // Refit on a width change, and nothing else.
    //
    // vis sizes its own canvas: `autoResize` defaults to true, so vis installs
    // its own ResizeObserver on its frame and calls `setSize()` for us. What it
    // does not do is re-frame the graph, so after the layout stacks below 900px
    // -- where the canvas changes width and the graph ends up off the visible
    // area -- this is what brings it back.
    //
    // `network.redraw()` used to sit here and it is NOT a repaint. vis's
    // `redraw()` is `emit("setSize")` followed by a draw: `setSize()` rewrites
    // the canvas backing store from `clientWidth`/`clientHeight`, and sets the
    // frame's height to `100%` -- a percentage, which resolves to `auto` when
    // the container's height is content-derived. It is: `.graph-main` is a flex
    // item in a row with no height of its own, so `#graph-container` takes its
    // height from the canvas inside it. So each pass read `clientHeight`, wrote it
    // back as `Math.round(clientHeight * devicePixelRatio)`, and fed the result
    // straight into the next pass. On a 1x display that is a fixed point and
    // nothing is visible; on a HiDPI one it is a ~1.25x growth per pass, so the
    // canvas -- and the page holding it -- grew without bound, which is the
    // 'the page is resized constantly' report. Calling a resize-observing
    // handler that resizes is the loop, whichever axis it resizes.
    //
    // Width only, and at most once per distinct width, for the same reason:
    // `ResizeObserver` delivers an entry for the change the handler itself
    // caused. The stacking case that motivates the observer changes the
    // *width*, so the width gate keeps the feature and drops the loop.
    if (typeof ResizeObserver !== 'undefined') {
      let lastWidth = container.clientWidth;
      graphResizeObserver = new ResizeObserver(function () {
        if (!network || !container.isConnected) return;
        const width = container.clientWidth;
        if (width === lastWidth) return;
        lastWidth = width;
        network.fit({ animation: false });
      });
      graphResizeObserver.observe(container);
    } else {
      let lastWidth = container.clientWidth;
      window.addEventListener('resize', function () {
        if (!network || !container.offsetParent) return;
        const width = container.clientWidth;
        if (width === lastWidth) return;
        lastWidth = width;
        network.fit({ animation: false });
      });
    }
  }

  function setGraphMode(mode) {
    isBuildMode = (mode === 'build');

    document.getElementById('mode-full').classList.toggle('active', mode === 'full');
    document.getElementById('mode-build').classList.toggle('active', mode === 'build');
    document.getElementById('build-status').style.display = isBuildMode ? '' : 'none';
    document.getElementById('clear-build-btn').style.display = isBuildMode ? '' : 'none';

    if (graphLoaded && graphData.nodes && graphData.edges) {
      rebuildNetwork();
    } else if (!graphLoaded) {
      loadGraph();
    }
    saveSessionState();
  }

  function destroyNetwork() {
    // The observer closes over the *global* `network`, not over the instance it
    // was created for, so a stale observer would happily refit the newest one.
    // Both halves are load-bearing: an observer alone keeps a detached canvas
    // being redrawn, and a network alone keeps its physics loop and canvas
    // listeners alive.
    if (graphResizeObserver) { graphResizeObserver.disconnect(); graphResizeObserver = null; }
    if (network) { network.destroy(); network = null; }
  }

  function rebuildNetwork() {
    destroyNetwork();

    if (isBuildMode && buildGraphNodes.size === 0) {
      const container = document.getElementById('graph-container');
      container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
      return;
    }

    if (isBuildMode && buildGraphNodes.size > 0) {
      const fullData = { nodes: graphData.nodes, edges: graphData.edges };
      const filteredNodes = new vis.DataSet(
        fullData.nodes.get().filter(n => buildGraphNodes.has(n.id)).map(n => ({
          id: n.id,
          label: n.label,
          name: n.name,
          group: n.group,
          shape: n.shape,
          size: n.size,
          font: n.font,
          // Carried so a theme change (or any rebuild) keeps the diary
          // node's palette; vis treats undefined as "use the default".
          color: n.color
        }))
      );
      const filteredEdges = new vis.DataSet(
        fullData.edges.get().filter(e => {
          return buildGraphNodes.has(e.from) && buildGraphNodes.has(e.to);
        }).map(e => ({
          from: e.from,
          to: e.to,
          label: e.label,
          font: e.font,
          arrows: e.arrows,
          color: e.color
        }))
      );
      initNetwork({ nodes: filteredNodes, edges: filteredEdges });
    } else {
      initNetwork(graphData);
    }
  }

  // Repaint an already-drawn graph after a theme change. graphData is the
  // master copy every network is built from, so updating it (and rebuilding
  // in build mode, whose network holds filtered copies) is enough; in full
  // mode vis redraws on the DataSet update. Diary nodes are identified by
  // graphRawLabelById: their dataset label is the entry name, not
  // 'DiaryEntry'.
  function applyGraphTheme() {
    if (!graphData.nodes || !graphData.edges) return;
    const palette = graphPalette();
    // Font colors are baked into the datasets when they are built, so the
    // repaint has to refresh them too -- updating only the edge/diary colors
    // leaves the old theme's label ink on the canvas.
    graphData.nodes.update(graphData.nodes.get().map((n) => {
      const entry = { id: n.id, font: { ...n.font, color: palette.label } };
      if (graphRawLabelById[n.id] === 'DiaryEntry') {
        entry.color = { background: palette.diaryBg, border: palette.diaryBorder };
      }
      return entry;
    }));
    graphData.edges.update(graphData.edges.get().map((e) => ({
      id: e.id,
      font: { ...e.font, color: palette.label },
      color: { color: palette.edge, highlight: palette.edgeHighlight },
    })));
    if (isBuildMode) rebuildNetwork();
  }

  function clearBuildGraph() {
    if (!confirm('Clear all nodes from the build graph?')) return;
    buildGraphNodes.clear();
    buildGraphEdges.clear();
    const container = document.getElementById('graph-container');
    container.innerHTML = '<p class="empty" style="padding-top: 3rem;">Select a memory and click "📍 Show on map" to start building your graph.</p>';
    updateBuildStatus();
    saveSessionState();
  }

  function updateBuildStatus() {
    const statusEl = document.getElementById('build-status');
    if (buildGraphNodes.size > 0) {
      statusEl.innerHTML = '<span class="count">' + buildGraphNodes.size + '</span> node' + (buildGraphNodes.size !== 1 ? 's' : '') + ' on map';
    } else {
      statusEl.innerHTML = '';
    }
  }

let contextMenu = null;
  let currentContextNodeData = null;
  // Whether the themechange listener has been registered. Once per page, not
  // once per network: rebuilds recreate the network and would stack listeners.
  let graphThemeWired = false;

  function showContextMenu(event, nodeId) {
    hideContextMenu();

    const x = event.clientX || event.pageX || 100;
    const y = event.clientY || event.pageY || 100;

    // Find node data from graphData first, then memories as fallback
    let nodeData = null;
    if (graphData && graphData.nodes) {
      try { nodeData = graphData.nodes.get(nodeId); } catch(e) {}
    }
    if (!nodeData) {
      nodeData = memories.find(m => m.id === nodeId);
    }
    if (!nodeData) {
      console.warn('[ContextMenu] Node not found:', nodeId);
      return;
    }

    contextMenu = document.createElement('div');
    contextMenu.className = 'context-menu';
    // Append before measuring, and clamp against the menu's real size. The
    // old Math.min(x, innerWidth - 200) assumed a >=200px viewport, so on a
    // phone the right edge ran off the screen and a tap in the left margin
    // produced a negative left.
    contextMenu.innerHTML = `
      <div class="context-menu-item" onclick="goToFact('${nodeId}')">📖 Go to fact</div>
      <div class="context-menu-separator"></div>
      <div class="context-menu-item" onclick="addToBuildGraph('${nodeId}')">📍 Show on map</div>
      <div class="context-menu-item" onclick="showAllConnected('${nodeId}')">🔗 Show all connected</div>
      <div class="context-menu-separator"></div>
      <div class="context-menu-item" onclick="removeNodeFromBuild('${nodeId}')">🗑️ Remove from map</div>
    `;

    document.body.appendChild(contextMenu);

    const menuW = contextMenu.offsetWidth;
    const menuH = contextMenu.offsetHeight;
    const margin = 8;
    contextMenu.style.left = Math.max(margin, Math.min(x, window.innerWidth - menuW - margin)) + 'px';
    contextMenu.style.top = Math.max(margin, Math.min(y, window.innerHeight - menuH - margin)) + 'px';

    currentContextNodeData = nodeData;

    // Use capture to catch clicks outside the menu
    setTimeout(() => {
      document.addEventListener('click', hideContextMenu, { capture: true });
      document.addEventListener('contextmenu', hideContextMenu, { capture: true });
    }, 0);
  }

  function hideContextMenu() {
    if (contextMenu) {
      contextMenu.remove();
      contextMenu = null;
      currentContextNodeData = null;
    }
    document.removeEventListener('click', hideContextMenu, { capture: true });
    document.removeEventListener('contextmenu', hideContextMenu, { capture: true });
  }

  // ---------------------------------------------------------------------------
  // Generic item-level hamburger menu used by fact pane and diary view.
  // items: [{icon, label, action, danger, separator}] — separator:true = divider
  // ---------------------------------------------------------------------------
  let _itemMenu = null;
  function _hideItemMenu() {
    if (_itemMenu) { _itemMenu.remove(); _itemMenu = null; }
    document.removeEventListener('click', _hideItemMenu, { capture: true });
  }

  function showItemMenu(anchorEl, items) {
    _hideItemMenu();
    const rect = anchorEl.getBoundingClientRect();
    const menu = document.createElement('div');
    menu.className = 'context-menu';
    menu.style.position = 'fixed';
    menu.style.minWidth = '200px';

    let html = '';
    for (const item of items) {
      if (item.separator) {
        html += `<div class="context-menu-separator"></div>`;
      } else {
        const dangerStyle = item.danger ? 'color:var(--danger);' : '';
        html += `<div class="context-menu-item" style="${dangerStyle}" data-action="${escHtml(item.action)}">${item.icon ? item.icon + ' ' : ''}${escHtml(item.label)}</div>`;
      }
    }
    menu.innerHTML = html;

    document.body.appendChild(menu);

    // Position: below anchor, right-aligned, flip up if near bottom
    const mh = menu.offsetHeight || 220;
    const mw = menu.offsetWidth  || 200;
    let top = rect.bottom + 4;
    let left = rect.right - mw;
    if (top + mh > window.innerHeight - 8) top = rect.top - mh - 4;
    if (left < 4) left = 4;
    menu.style.top  = top  + 'px';
    menu.style.left = left + 'px';

    // Wire up clicks
    menu.addEventListener('click', (e) => {
      const el = e.target.closest('.context-menu-item');
      if (!el) return;
      _hideItemMenu();
      const action = el.dataset.action;
      const fn = window[action];
      if (typeof fn === 'function') fn();
    });

    _itemMenu = menu;
    setTimeout(() => {
      document.addEventListener('click', _hideItemMenu, { capture: true });
    }, 0);
  }

  async function goToFact(nodeId) {
    hideContextMenu();
    jumpToMemory(nodeId);
  }

  async function addToBuildGraph(nodeId) {
    hideContextMenu();
    switchTab('graph');

    // Force build mode if not already
    if (!isBuildMode) {
      setGraphMode('build');
    }

    await showOnMap(nodeId);
  }

  async function showOnMap(id) {
    if (!isBuildMode) {
      switchTab('graph');
      openInGraph(id);
      return;
    }

    if (!graphLoaded || !network) {
      await loadGraph();
    }

    // Wait for network to be ready
    if (network && !network._stabilized) {
      await new Promise(resolve => {
        const check = () => {
          if (network._stabilized) resolve();
          else setTimeout(check, 200);
        };
        check();
      });
    }

    if (buildGraphNodes.has(id)) {
      if (network) {
        network.focus(id, { scale: 1.5, offset: graphLeftFocusOffset(), animation: { duration: 1000, easingFunction: 'easeInOutQuad' } });
        network.selectNodes([id]);
      }
      showGraphItemPanel(id);
      toast('Node already on map');
      return;
    }

    try {
      const scope = graphScopeParams();
      const palette = graphPalette();
      const focusData = await api.get('graph/focus/' + id, scope);

      buildGraphNodes.add(focusData.center.id);

      // "Show all connected" must add only what the current filters admit,
      // otherwise picking a client and then expanding a node quietly brings
      // back everything that filter was hiding.
      const hiddenByCategory = [];
      const newNodes = [];
      for (const node of focusData.nodes) {
        if (buildGraphNodes.has(node.id)) continue;
        if (!nodeInCategory(node)) { hiddenByCategory.push(node.name || node.id); continue; }
        buildGraphNodes.add(node.id);
        newNodes.push({
          id: node.id,
          label: truncateText(node.name, 20),
          name: node.name,
          group: node.category,
          shape: 'dot',
          size: 10,
          font: { size: 12, face: 'Inter', color: palette.label }
        });
      }

      const connData = await api.get('graph/connections/' + id);

      for (const [relType, connections] of Object.entries(connData)) {
        for (const conn of connections) {
          if (buildGraphNodes.has(conn.id)) continue;
          if (!nodeInCategory(conn)) { hiddenByCategory.push(conn.name || conn.id); continue; }
          buildGraphNodes.add(conn.id);
          newNodes.push({
            id: conn.id,
            label: truncateText(conn.name, 20),
            name: conn.name,
            group: conn.category,
            shape: 'dot',
            size: 10,
            font: { size: 12, face: 'Inter', color: palette.label }
          });
        }
      }

      updateBuildStatus();

      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(id, { scale: 1.5, offset: graphLeftFocusOffset(), animation: { duration: 1000, easingFunction: 'easeInOutQuad' } });
          network.selectNodes([id]);
        }
        showGraphItemPanel(id);
      }, 300);

      toast('📍 Added to map'
        + (hiddenByCategory.length ? ' (' + hiddenByCategory.length + ' hidden by the category filter)' : ''));
    } catch(e) {
      toast('⚠️ Error loading node: ' + e.message);
    }
  }

  async function showAllConnected(nodeId) {
    hideContextMenu();

    // Ensure network is ready
    if (!graphLoaded || !network) await loadGraph();
    if (network && !network._stabilized) {
      await new Promise(resolve => {
        const check = () => {
          if (network._stabilized) resolve();
          else setTimeout(check, 200);
        };
        check();
      });
    }

    try {
      const neighbors = await api.get('graph/neighbors/' + nodeId, graphScopeParams());

      // The category filter applies here too. It never did, which is why
      // "show all connected" pulled in nodes the user had just filtered out.
      let addedCount = 0;
      let skipped = 0;
      for (const neighbor of neighbors) {
        if (buildGraphNodes.has(neighbor.id)) continue;
        if (!nodeInCategory(neighbor)) { skipped++; continue; }
        buildGraphNodes.add(neighbor.id);
        addedCount++;
      }

      updateBuildStatus();
      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(nodeId, { scale: 1.2, offset: graphLeftFocusOffset(), animation: { duration: 800, easingFunction: 'easeInOutQuad' } });
        }
      }, 500);

      if (addedCount === 0 && skipped > 0) {
        toast('🔗 Nothing added — all ' + skipped + ' connected node' + (skipped !== 1 ? 's are' : ' is') + ' outside the selected categories');
      } else {
        toast('🔗 Added ' + addedCount + ' connected node' + (addedCount !== 1 ? 's' : '')
          + (skipped ? ' (' + skipped + ' outside the selected categories)' : ''));
      }
    } catch(e) {
      toast('⚠️ Error: ' + e.message);
    }
  }

  async function showConnectionType(nodeId, relType) {
    hideContextMenu();

    try {
      const connections = await api.get('graph/connections/' + nodeId, graphScopeParams());
      const connList = connections[relType] || [];

      let addedCount = 0;
      let skipped = 0;
      for (const conn of connList) {
        if (buildGraphNodes.has(conn.id)) continue;
        if (!nodeInCategory(conn)) { skipped++; continue; }
        buildGraphNodes.add(conn.id);
        addedCount++;
      }

      updateBuildStatus();
      rebuildNetwork();
      saveSessionState();

      setTimeout(() => {
        if (network) {
          network.focus(nodeId, { scale: 1.2, offset: graphLeftFocusOffset(), animation: { duration: 800, easingFunction: 'easeInOutQuad' } });
        }
      }, 300);

      toast(`🔗 Added ${addedCount} node${addedCount !== 1 ? 's' : ''} via ${relType}`
        + (skipped ? ` (${skipped} outside the selected categories)` : ''));
    } catch(e) {
      toast('⚠️ Error: ' + e.message);
    }
  }

  function removeNodeFromBuild(nodeId) {
    hideContextMenu();
    buildGraphNodes.delete(nodeId);
    buildGraphEdges.delete(nodeId);
    updateBuildStatus();
    rebuildNetwork();
    saveSessionState();
    toast('🗑️ Node removed from graph');
  }

  function truncateText(text, maxLen) {
    if (!text) return "";
    return text.length > maxLen ? text.substring(0, maxLen) + '...' : text;
  }

  function escHtml(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
