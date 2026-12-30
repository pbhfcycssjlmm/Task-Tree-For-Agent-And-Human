/* SPDX-License-Identifier: Apache-2.0 */
(function () {
  const ST_ZH = {
    in_progress: '进行中', preempted: '插队挂起', blocked: '阻塞',
    pending: '待做', paused: '暂停', done: '已完成', cancelled: '已取消'
  };
  const FILTER_ZH = { active: '运行中', queued: '待办/暂停', done: '已完成', all: '全部' };
  const ACTIVE_STATUSES = new Set(['in_progress', 'preempted', 'blocked']);
  const QUEUED_STATUSES = new Set(['pending', 'paused']);
  const DONE_STATUSES = new Set(['done', 'cancelled']);
  const CHECK_DONE_STATUSES = new Set(['pass', 'fixed', 'deferred']);
  const VALID_FILTERS = new Set(['active', 'queued', 'done', 'all']);
  const VALID_TABS = new Set(['detail', 'inbox', 'telemetry', 'agents']);
  const AGENT_KIND_ZH = { coordinator: '主控', standalone: '独立窗口', swarm_worker: 'Swarm', external: '外部' };
  const EVENT_ST_ZH = { pending: '待接管', claimed: '处理中', done: '已完成', failed: '失败' };
  const FILTER_STORAGE_KEY = 'tasktree.statusFilter.v1';
  const PRIO_ORD = { P0: 0, P1: 1, P2: 2, P3: 3 };
  const ST_ORD = { in_progress: 0, preempted: 1, blocked: 2, pending: 3, paused: 4, done: 5, cancelled: 6 };

  const SVG_CHEV = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const SVG_LEAF = '<svg width="8" height="8" viewBox="0 0 8 8" fill="none" aria-hidden="true"><circle cx="4" cy="4" r="2" fill="currentColor"/></svg>';
  const SVG_PLAY = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.5 3L12.5 8L4.5 13V3Z" fill="currentColor"/></svg>';
  const SVG_CLOCK = '<svg width="11" height="11" viewBox="0 0 16 16" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="6" stroke="currentColor" stroke-width="1.5"/><path d="M8 4.6V8.2L10.4 9.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
  const safeDomId = s => String(s || '').replace(/[^a-zA-Z0-9_-]/g, '_');

  function checkGlyph(st) {
    if (st === 'pass' || st === 'fixed') return '✓';
    if (st === 'deferred') return '↷';
    if (st === 'fail') return '✗';
    return '○';
  }

  function localTzTag(d) {
    const offMin = -d.getTimezoneOffset();
    const sign = offMin >= 0 ? '+' : '-';
    const abs = Math.abs(offMin);
    const hh = Math.floor(abs / 60);
    const mm = abs % 60;
    return mm ? `UTC${sign}${hh}:${String(mm).padStart(2, '0')}` : `UTC${sign}${hh}`;
  }

  function fmtLocalTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    const pad = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function fmtShortTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    const pad = n => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtLocalWithTz(iso) {
    const ts = fmtLocalTime(iso);
    if (!ts) return '';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? ts : `${ts} ${localTzTag(d)}`;
  }

  let renderChildrenMap = null;
  let renderLatestIsoMemo = null;

  function buildRenderIndex(nodes) {
    const cmap = new Map();
    Object.values(nodes || {}).forEach(n => {
      const pid = n.parent_id || null;
      if (!cmap.has(pid)) cmap.set(pid, []);
      cmap.get(pid).push(n);
    });
    cmap.forEach(arr => {
      arr.sort((a, b) =>
        (PRIO_ORD[a.priority] ?? 9) - (PRIO_ORD[b.priority] ?? 9) ||
        (ST_ORD[a.status] ?? 9) - (ST_ORD[b.status] ?? 9) ||
        a.id.localeCompare(b.id, undefined, { numeric: true })
      );
    });
    renderChildrenMap = cmap;
    renderLatestIsoMemo = new Map();
  }

  function nodeOwnLatestIso(n) {
    if (!n) return '';
    const cands = [n.updated_at, n.created_at, n.checkpoint && n.checkpoint.saved_at];
    (n.async_handles || []).forEach(h => { if (h && h.updated_at) cands.push(h.updated_at); });
    (n.evidence || []).forEach(e => { if (e && e.added_at) cands.push(e.added_at); });
    let bestIso = '';
    let bestMs = -1;
    cands.forEach(ts => {
      if (!ts) return;
      const ms = Date.parse(ts);
      if (!isNaN(ms) && ms > bestMs) { bestMs = ms; bestIso = ts; }
    });
    return bestIso;
  }

  function latestProgressIso(nodes, id, seen) {
    if (!id) return '';
    if (!seen && renderLatestIsoMemo && renderLatestIsoMemo.has(id)) {
      return renderLatestIsoMemo.get(id);
    }
    const visited = seen || new Set();
    if (visited.has(id)) return '';
    visited.add(id);
    const n = nodes && nodes[id];
    if (!n) return '';
    let bestIso = nodeOwnLatestIso(n);
    let bestMs = bestIso ? Date.parse(bestIso) : -1;
    const kids = renderChildrenMap ? (renderChildrenMap.get(id) || []) : childrenOf(nodes, id);
    for (let i = 0; i < kids.length; i++) {
      const c = kids[i];
      const subIso = latestProgressIso(nodes, c.id, visited);
      if (!subIso) continue;
      const ms = Date.parse(subIso);
      if (!isNaN(ms) && ms > bestMs) { bestMs = ms; bestIso = subIso; }
    }
    if (renderLatestIsoMemo) renderLatestIsoMemo.set(id, bestIso);
    return bestIso;
  }

  function renderRef(ref) {
    if (!ref) return '';
    const s = String(ref);
    if (/^https?:\/\//i.test(s)) {
      return `<a class="ext-link" href="${esc(s)}" target="_blank" rel="noopener noreferrer">${esc(s)}</a>`;
    }
    return `<code class="ref-code">${esc(s)}</code>`;
  }

  const isStatic = Boolean(window.__TASKTREE_SNAPSHOT__);
  function loadSavedFilter() {
    if (isStatic) return 'active';
    try {
      const saved = window.localStorage.getItem(FILTER_STORAGE_KEY);
      if (saved && VALID_FILTERS.has(saved)) return saved;
    } catch (_) {}
    return 'active';
  }
  function saveFilter(next) {
    if (isStatic) return;
    try { window.localStorage.setItem(FILTER_STORAGE_KEY, next); } catch (_) {}
  }

  let payload = null;
  let lastRenderedSig = '';
  let initialUiVersion = null;
  let latestUiVersion = null;
  let dismissedUiVersion = null;
  let pendingUiReload = false;
  let reloading = false;
  let selectedId = null;
  let activeTab = 'detail';
  let statusFilter = loadSavedFilter();
  let searchQ = '';
  const collapsed = new Set();
  const expandedDoneGroups = new Set();
  const toggledChecklists = new Set();
  const expandedPathSteps = new Set();
  const CHK_ST_ZH = { pass: '已通过', fixed: '已修复', deferred: '已延后', fail: '失败', pending: '待完成' };
  let agentsState = { agents: [], counts: { total: 0, managed: 0, discovered: 0, watcher_alive: 0 } };
  let agentEvents = [];
  let lastAgentsSig = '';
  let openBindAgentId = null;
  let openDispatchAgentId = null;
  let openAdoptAgentId = null;
  let inboxRouteInfo = { node_id: '', route: null };

  const fmtRunState = raw => String(raw || '').replace(/^RUN_STATE_/i, '').trim();
  const splitCsv = raw => String(raw || '').split(/[,，]/).map(s => s.trim()).filter(Boolean);
  const hasOpenAgentForm = () => Boolean(openBindAgentId || openDispatchAgentId || openAdoptAgentId);

  function isChecklistOpen(n) {
    const items = (n && n.checklist) || [];
    if (!items.length) return false;
    const defOpen = ACTIVE_STATUSES.has(n.status) && items.length <= 5;
    return toggledChecklists.has(n.id) ? !defOpen : defOpen;
  }

  function renderTriggerChip(n) {
    const by = n && n.metadata && n.metadata.trigger_by;
    const rule = n && n.metadata && n.metadata.trigger_rule;
    if (!by && !rule) return '';
    const lbl = String(by || '条件触发').trim();
    const tip = rule ? `触发主体：${lbl}\n唤醒条件：${rule}` : `触发主体：${lbl}`;
    return `<span class="trigger-chip" title="${esc(tip)}">⚡ ${esc(lbl)}</span>`;
  }

  function renderModelChip(n) {
    const raw = n && n.metadata && (n.metadata.model || n.metadata.worker_model);
    if (!raw) return '';
    const s = String(raw).trim();
    if (!s) return '';
    const low = s.toLowerCase();
    let cls = 'model-med';
    if (low.includes('claude')) cls = 'model-claude';
    else if (low.includes('low') || low.includes('0-token') || low.includes('lite')) cls = 'model-low';
    else if (low.includes('high') || low.includes('xhigh')) cls = 'model-high';
    const shortLbl = s
      .replace(/^Gemini\s+/i, '')
      .replace(/^Claude\s+/i, 'Claude ')
      .replace(/\s*\((High|Medium|Low|XHigh)\)/i, (_, lvl) => ' ' + lvl[0].toUpperCase() + lvl.slice(1).toLowerCase());
    return `<span class="model-chip ${cls}" title="分配模型：${esc(s)}">${esc(shortLbl)}</span>`;
  }

  function renderDepBadge(nodes, n) {
    const deps = (n && n.depends_on) || [];
    if (!deps.length || isTerminal(n)) return '';
    const unmet = deps.filter(d => !isTerminal(nodes[d]));
    const met = deps.filter(d => isTerminal(nodes[d]));
    if (unmet.length) {
      const tip = unmet.map(d => {
        const dn = nodes[d];
        return dn ? `${d}（${ST_ZH[dn.status] || dn.status}）：${dn.title}` : d;
      }).join('\n');
      return `<span class="dep-mini" title="阻塞中前置依赖：\n${esc(tip)}">等 ${esc(unmet.join(','))}</span>`;
    }
    const metTip = met.map(d => {
      const dn = nodes[d];
      return dn ? `✓ ${d}（已完成）：${dn.title}` : `✓ ${d}`;
    }).join('\n');
    return `<span class="dep-mini dep-met" title="前置依赖已全部满足：\n${esc(metTip)}">✓ ${esc(met.join(','))} 已就绪</span>`;
  }

  function renderChkInline(n) {
    const items = (n && n.checklist) || [];
    if (!items.length || !isChecklistOpen(n)) return '';
    return `<div class="node-chk-list">` + items.map(c => {
      const isDone = CHECK_DONE_STATUSES.has(c.status);
      const cls = isDone ? 'is-pass' : (c.status === 'fail' ? 'is-fail' : 'is-pending');
      const stZh = CHK_ST_ZH[c.status] || c.status;
      const noteHtml = c.note ? `<span class="chk-item-note" title="${esc(c.note)}">— ${esc(c.note)}</span>` : '';
      return `<div class="chk-item ${cls}"><span class="chk-glyph" aria-hidden="true">${checkGlyph(c.status)}</span>` +
        `<span class="chk-item-lbl">${esc(c.label || c.key)}</span>` +
        `<span class="chk-item-st">${esc(stZh)}</span>${noteHtml}</div>`;
    }).join('') + `</div>`;
  }

  function renderPathStepsHtml(nodes, parentId, highlightId) {
    const kids = childrenOf(nodes, parentId);
    if (kids.length < 2) return '';
    const buckets = [
      { key: 'active', label: '进行中', cls: 'b-active', list: kids.filter(k => statusBucket(k.status) === 'active') },
      { key: 'queued', label: '未完成 / 待命', cls: 'b-queued', list: kids.filter(k => statusBucket(k.status) === 'queued') },
      { key: 'done', label: '已完成', cls: 'b-done', list: kids.filter(k => statusBucket(k.status) === 'done') },
    ].filter(b => b.list.length > 0);
    return `<div class="path-steps-panel">` + buckets.map(b =>
      `<div class="path-band ${b.cls}">` +
      `<div class="path-band-head"><span class="path-band-dot"></span><span>${esc(b.label)}</span><span class="path-band-cnt">${b.list.length}</span></div>` +
      `<ul class="path-step-list">` + b.list.map(k => {
        const chk = k.checklist || [];
        const chkTag = chk.length
          ? `<span class="chk-mini-sm">${chk.filter(c => CHECK_DONE_STATUSES.has(c.status)).length}/${chk.length}</span>`
          : '';
        const dep = renderDepBadge(nodes, k);
        const hi = k.id === highlightId ? ' is-current' : '';
        return `<li class="path-step-row${hi}" data-jump-node="${esc(k.id)}">` +
          `<span class="node-id">${esc(k.id)}</span>` +
          `<span class="path-step-title">${esc(k.title)}</span>` +
          `<span class="path-step-meta">${chkTag}${dep}<span class="pill st-${esc(k.status)}">${esc(ST_ZH[k.status] || k.status)}</span></span>` +
          `</li>`;
      }).join('') + `</ul></div>`
    ).join('') + `</div>`;
  }

  function statusBucket(st) {
    if (ACTIVE_STATUSES.has(st)) return 'active';
    if (QUEUED_STATUSES.has(st)) return 'queued';
    if (DONE_STATUSES.has(st)) return 'done';
    return 'queued';
  }
  function isTerminal(n) { return Boolean(n && DONE_STATUSES.has(n.status)); }

  function hasDraftInput() {
    const el = document.getElementById('inbox-text');
    return Boolean(el && (el.value || '').trim());
  }

  function triggerReload() {
    if (reloading) return;
    reloading = true;
    window.location.reload();
  }

  function checkUiVersion(ver) {
    if (isStatic || !ver || reloading) return false;
    if (!initialUiVersion) {
      initialUiVersion = ver;
      latestUiVersion = ver;
      return false;
    }
    latestUiVersion = ver;
    if (ver === initialUiVersion) return false;
    pendingUiReload = true;
    if (!hasDraftInput()) {
      triggerReload();
      return true;
    }
    if (dismissedUiVersion !== ver) {
      const bar = document.getElementById('ui-update-bar');
      if (bar) bar.hidden = false;
    }
    return false;
  }

  async function loadData(force) {
    if (isStatic) {
      payload = window.__TASKTREE_SNAPSHOT__;
      render();
      return;
    }
    try {
      const r = await fetch('/api/tree', { cache: 'no-store' });
      if (!r.ok) return;
      const next = await r.json();
      if (checkUiVersion(next.ui_version)) return;
      const t = next.tree || {};
      const inboxSig = (t.human_inbox || []).map(x => `${x.note_id}:${x.acked ? 1 : 0}`).join(',');
      const sig = `${t.updated_at || ''}|${t.active_node_id || ''}|${inboxSig}|${JSON.stringify(t.extensions || {})}`;
      if (!force && sig === lastRenderedSig) return;
      lastRenderedSig = sig;
      payload = next;
      render();
    } catch (_) {}
  }

  function childrenOf(nodes, pid) {
    if (renderChildrenMap) return renderChildrenMap.get(pid || null) || [];
    return Object.values(nodes)
      .filter(n => (n.parent_id || null) === pid)
      .sort((a, b) =>
        (PRIO_ORD[a.priority] ?? 9) - (PRIO_ORD[b.priority] ?? 9) ||
        (ST_ORD[a.status] ?? 9) - (ST_ORD[b.status] ?? 9) ||
        a.id.localeCompare(b.id, undefined, { numeric: true })
      );
  }
  function matchesFilter(n, flt) {
    return flt === 'all' || statusBucket(n.status) === flt;
  }

  function matchesSearch(n) {
    if (!searchQ) return true;
    const hay = [
      n.id, n.title, n.summary,
      (n.tags || []).join(' '),
      n.checkpoint ? n.checkpoint.summary : '',
      n.checkpoint ? n.checkpoint.next_action : ''
    ].join(' ').toLowerCase();
    return hay.includes(searchQ);
  }

  function matchesNode(n) {
    return matchesFilter(n, statusFilter) && matchesSearch(n);
  }

  function hasVisibleInSubtree(nodes, id) {
    const n = nodes[id];
    if (!n) return false;
    if (matchesNode(n)) return true;
    return childrenOf(nodes, id).some(c => hasVisibleInSubtree(nodes, c.id));
  }

  function isPureDoneSubtree(nodes, id) {
    const n = nodes[id];
    if (!n || !isTerminal(n)) return false;
    return childrenOf(nodes, id).every(c => isPureDoneSubtree(nodes, c.id));
  }

  function countVisibleSubtree(nodes, id) {
    const n = nodes[id];
    if (!n || !hasVisibleInSubtree(nodes, id)) return 0;
    return 1 + childrenOf(nodes, id).reduce((acc, c) => acc + countVisibleSubtree(nodes, c.id), 0);
  }

  function computeBucketCounts(nodes) {
    const out = { active: 0, queued: 0, done: 0, all: 0 };
    Object.values(nodes || {}).forEach(n => {
      out.all++;
      out[statusBucket(n.status)]++;
    });
    return out;
  }

  function syncFilterTabs(nodes) {
    const cnts = nodes ? computeBucketCounts(nodes) : null;
    document.querySelectorAll('#status-filters .flt-btn').forEach(btn => {
      const st = btn.getAttribute('data-st');
      const isAct = st === statusFilter;
      btn.classList.toggle('active', isAct);
      btn.setAttribute('aria-pressed', isAct ? 'true' : 'false');
      const cntEl = btn.querySelector('[data-cnt]');
      if (cnts && cntEl && Object.prototype.hasOwnProperty.call(cnts, st)) {
        cntEl.textContent = String(cnts[st]);
      }
    });
    return cnts;
  }

  function renderTopbar(tree, resume) {
    document.getElementById('proj-title').textContent = tree.project || 'Task-Tree';
    const mp = document.getElementById('mode-pill');
    const mt = document.getElementById('mode-text');
    if (mt) mt.textContent = isStatic ? 'STATIC SNAPSHOT' : 'LIVE · 2s';
    mp.className = 'mode-pill' + (isStatic ? ' static' : '');
    const tsEl = document.getElementById('updated-ts');
    const tsFmt = fmtLocalWithTz(tree.updated_at || '');
    tsEl.textContent = tsFmt;
    tsEl.title = 'UTC: ' + (tree.updated_at || '');

    const c = resume.counts || {};
    const tot = Object.keys(tree.nodes || {}).length;
    document.getElementById('top-stats').innerHTML =
      `<span class="stat-item">总计 <strong>${tot}</strong></span>` +
      `<span class="stat-item"><span class="stat-dot s-active"></span>进行中 <strong>${c.in_progress || 0}</strong></span>` +
      ((c.preempted || 0) > 0 ? `<span class="stat-item"><span class="stat-dot s-preempt"></span>挂起 <strong>${c.preempted}</strong></span>` : '') +
      ((c.blocked || 0) > 0 ? `<span class="stat-item"><span class="stat-dot s-blocked"></span>阻塞 <strong>${c.blocked}</strong></span>` : '') +
      `<span class="stat-item"><span class="stat-dot s-done"></span>已完成 <strong>${c.done || 0}</strong></span>`;
  }

  function renderRibbon(tree, resume) {
    const active = resume.active || null;
    const suspended = resume.suspended_stack || [];
    const focusValEl = document.getElementById('ribbon-focus-val');
    const stackBadgeEl = document.getElementById('ribbon-stack-badge');
    const popBtn = document.getElementById('btn-pop-focus');

    if (active) {
      focusValEl.textContent = `${active.id} · ${active.title}`;
      focusValEl.title = `${active.id} ${active.title}`;
    } else {
      focusValEl.textContent = '当前无活跃焦点';
      focusValEl.title = '';
    }
    if (suspended.length > 0) {
      stackBadgeEl.hidden = false;
      stackBadgeEl.textContent = `挂起 ${suspended.length}`;
    } else {
      stackBadgeEl.hidden = true;
    }
    if (popBtn) {
      popBtn.style.display = (!isStatic && (active || suspended.length > 0)) ? '' : 'none';
    }

    const handles = resume.running_handles || [];
    document.getElementById('handles-cnt').textContent = String(handles.length);
    const hDot = document.getElementById('ribbon-handles-dot');
    if (hDot) hDot.className = 'ribbon-dot ' + (handles.length > 0 ? 'tone-ok' : '');
    const hValEl = document.getElementById('ribbon-handles-val');
    if (handles.length > 0) {
      const byKind = {};
      handles.forEach(h => { byKind[h.kind || 'task'] = (byKind[h.kind || 'task'] || 0) + 1; });
      const summary = Object.entries(byKind).map(([k, v]) => `${k} ×${v}`).join(' · ');
      hValEl.textContent = summary;
      hValEl.title = handles.map(h => `[${h.kind}] ${h.label}`).join('\n');
    } else {
      hValEl.textContent = '暂无运行中的异步句柄';
      hValEl.title = '';
    }
    const exts = tree.extensions || {};
    const extKeys = Object.keys(exts);
    const extsWrap = document.getElementById('ribbon-exts');
    if (extsWrap) {
      extsWrap.innerHTML = extKeys.map(k => {
        const p = exts[k] || {};
        const st = p.status || '';
        const tileCls = st === 'alert' ? 'ribbon-alert' : (st === 'warn' || st === 'warning' ? 'ribbon-warn' : (st === 'ok' ? 'ribbon-ok' : ''));
        const dotCls = st === 'alert' ? 'tone-alert' : (st === 'warn' || st === 'warning' ? 'tone-warn' : (st === 'ok' ? 'tone-ok' : ''));
        const items = Array.isArray(p.items) ? p.items : [];
        const rawSub = p.banner
          ? String(p.banner).replace(/^[✓✔⚠!]\s*/, '')
          : (items.length ? items.slice(0, 2).map(it => it.label || '').filter(Boolean).join(' · ') + (items.length > 2 ? ` 等 ${items.length} 项` : '') : '点击查看详情');
        return `<button type="button" class="ribbon-tile ${tileCls}" data-ribbon-ext="${esc(k)}" title="${esc(p.title || k)}${p.banner ? '\n' + esc(p.banner) : ''}">` +
          `<div class="ribbon-head">` +
          `<span class="ribbon-dot ${dotCls}" aria-hidden="true"></span>` +
          `<span class="ribbon-label">${esc(p.title || k)}</span>` +
          (p.badge ? `<span class="ribbon-badge mono">${esc(p.badge)}</span>` : '') +
          `</div>` +
          `<div class="ribbon-val">${esc(rawSub)}</div>` +
          `</button>`;
      }).join('');
    }
  }

  function renderTree(tree, rollups, cnts) {
    const nodes = tree.nodes || {};
    const totalNodes = Object.keys(nodes).length;
    const rootEl = document.getElementById('tree-root');
    let visibleCount = 0;
    let matchedCount = 0;
    let contextCount = 0;
    let archivedCount = 0;

    function renderNodeItem(n) {
      const directMatch = matchesNode(n);
      if (directMatch) matchedCount++;
      else contextCount++;
      visibleCount++;

      const allKids = childrenOf(nodes, n.id);
      const visKids = allKids.filter(c => hasVisibleInSubtree(nodes, c.id));
      const isCol = collapsed.has(n.id);
      const rp = rollups[n.id] || { done: 0, total: 1, pct: 0 };
      const cls = ['node-row', 'st-' + n.status];
      if (n.id === selectedId) cls.push('selected');
      if (n.id === tree.active_node_id) cls.push('is-active');
      else if (n.status === 'preempted') cls.push('is-preempted');
      if (!directMatch) cls.push('is-context');

      const twisty = visKids.length
        ? `<button type="button" class="twisty" data-toggle="${esc(n.id)}" aria-expanded="${isCol ? 'false' : 'true'}" aria-label="展开或收起子节点">${SVG_CHEV}</button>`
        : `<span class="twisty leaf" aria-hidden="true">${SVG_LEAF}</span>`;
      const focusDot = n.id === tree.active_node_id ? '<span class="focus-dot" title="当前焦点"></span>' : '';
      const prog = allKids.length
        ? `<span class="prog-mini" title="子任务完成度：${rp.done}/${rp.total}（${rp.pct}%，随探索动态新增）"><span class="prog-track"><span class="prog-fill" style="width:${rp.pct}%"></span></span>${rp.done}/${rp.total}</span>`
        : '';
      const chkItems = n.checklist || [];
      let chkTag = '';
      if (chkItems.length) {
        const passed = chkItems.filter(c => CHECK_DONE_STATUSES.has(c.status)).length;
        const chkOpen = isChecklistOpen(n);
        const tipLines = chkItems.map(c => `${checkGlyph(c.status)} ${c.label || c.key}`).join('\n');
        chkTag = `<button type="button" class="chk-mini${passed === chkItems.length ? ' all-pass' : ''}${chkOpen ? ' is-open' : ''}" data-toggle-chk="${esc(n.id)}" aria-expanded="${chkOpen ? 'true' : 'false'}" title="点击展开/收起门禁明细（${passed}/${chkItems.length}）&#10;${esc(tipLines)}">门禁 ${passed}/${chkItems.length} <span class="chk-caret">${chkOpen ? '▴' : '▾'}</span></button>`;
      }
      const depTag = renderDepBadge(nodes, n);
      const trigTag = renderTriggerChip(n);
      const modelTag = renderModelChip(n);
      let pathPill = '';
      if (allKids.length >= 2 && statusFilter !== 'all') {
        const pDone = allKids.filter(c => statusBucket(c.status) === 'done').length;
        const pAct = allKids.filter(c => statusBucket(c.status) === 'active').length;
        const pQ = allKids.filter(c => statusBucket(c.status) === 'queued').length;
        const pOpen = expandedPathSteps.has(n.id);
        pathPill = `<button type="button" class="path-pill${pOpen ? ' is-open' : ''}" data-toggle-path="${esc(n.id)}" aria-expanded="${pOpen ? 'true' : 'false'}" title="点击查看本路径全部 ${allKids.length} 个步骤（已完成 ${pDone} · 进行中 ${pAct} · 未完成 ${pQ}）">路径步骤 ✓${pDone} ●${pAct} ○${pQ} <span>${pOpen ? '▴' : '▾'}</span></button>`;
      }
      const latestIso = latestProgressIso(nodes, n.id);
      const updTag = latestIso
        ? `<span class="node-updated" title="最新进度更新：${esc(fmtLocalWithTz(latestIso))}">${SVG_CLOCK}<span>${esc(fmtShortTime(latestIso))}</span></span>`
        : '';
      const ctxTag = !directMatch ? '<span class="ctx-tag">路径</span>' : '';

      const runningH = (n.async_handles || []).filter(h => h.status === 'running' || h.status === 'waiting');
      const handlesRow = runningH.length
        ? '<div class="node-handles-row">' + runningH.map(h => {
            const meta = [];
            if (h.pid != null) meta.push(`PID ${h.pid}`);
            if (h.lease_minutes != null) meta.push(`TTL ${h.lease_minutes}m`);
            if (h.heartbeat_file) meta.push('HB');
            const metaHtml = meta.length ? `<span class="handle-chip-meta">${esc(meta.join('·'))}</span>` : '';
            const fullTip = `${h.kind}: ${h.label}${meta.length ? ' [' + meta.join(' · ') + ']' : ''}`;
            return `<span class="handle-chip" title="${esc(fullTip)}"><span class="handle-chip-kind">${esc(h.kind)}</span><span class="handle-chip-label">${esc(h.label)}</span>${metaHtml}</span>`;
          }).join('') + '</div>'
        : '';
      const chkInlineRow = renderChkInline(n);
      const pathPanelHtml = (allKids.length >= 2 && statusFilter !== 'all' && expandedPathSteps.has(n.id))
        ? renderPathStepsHtml(nodes, n.id, selectedId)
        : '';

      const subChips = [ctxTag, prog, pathPill, chkTag, depTag, trigTag, modelTag, `<span class="owner-tag">${esc(n.owner)}</span>`].filter(Boolean).join('');
      const subMetaRow = subChips ? `<div class="node-submeta">${subChips}</div>` : '';

      return `<li class="tree-item"><div class="${cls.join(' ')}" data-select="${esc(n.id)}">` +
        `<div class="node-main">` +
        `<span class="node-lead">${twisty}<span class="pill prio-${esc(n.priority)}">${esc(n.priority)}</span><span class="node-id">${esc(n.id)}</span>${focusDot}</span>` +
        `<span class="node-title">${esc(n.title)}</span>` +
        `<span class="node-meta"><span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span>${updTag}</span>` +
        `</div>${subMetaRow}${handlesRow}${chkInlineRow}${pathPanelHtml}</div>` +
        (!isCol ? buildBranch(n.id, isTerminal(n)) : '') + '</li>';
    }

    function buildBranch(pid, parentIsTerminal) {
      const kids = childrenOf(nodes, pid).filter(c => hasVisibleInSubtree(nodes, c.id));
      if (!kids.length) return '';

      const shouldGroupDone = statusFilter === 'all' && !parentIsTerminal && !searchQ;
      let mainKids = kids;
      const doneKids = [];
      if (shouldGroupDone) {
        mainKids = [];
        kids.forEach(c => {
          if (isPureDoneSubtree(nodes, c.id)) doneKids.push(c);
          else mainKids.push(c);
        });
      }

      let html = '<ul class="tree-branch">' + mainKids.map(renderNodeItem).join('');
      if (doneKids.length) {
        const groupKey = pid || '__ROOT__';
        const isOpen = expandedDoneGroups.has(groupKey);
        const totalDoneNodes = doneKids.reduce((acc, c) => acc + countVisibleSubtree(nodes, c.id), 0);
        if (!isOpen) archivedCount += totalDoneNodes;
        const subHint = totalDoneNodes > doneKids.length
          ? `<span class="archive-sub">含 ${totalDoneNodes} 节点</span>`
          : '';
        html += `<li class="tree-item done-archive-item">` +
          `<button type="button" class="done-archive-toggle${isOpen ? ' open' : ''}" data-archive-toggle="${esc(groupKey)}" aria-expanded="${isOpen ? 'true' : 'false'}">` +
          `<span class="archive-chev" style="${isOpen ? 'transform:rotate(90deg)' : ''}">${SVG_CHEV}</span>` +
          `<span class="archive-lbl">已完成归档</span>` +
          `<span class="archive-cnt">${doneKids.length}</span>` +
          `${subHint}` +
          `<span class="archive-hint">${isOpen ? '收起' : '展开'}</span>` +
          `</button>` +
          (isOpen ? `<ul class="tree-branch done-archive-list">${doneKids.map(renderNodeItem).join('')}</ul>` : '') +
          `</li>`;
      }
      html += '</ul>';
      return html;
    }
    function buildUpNextTray() {
      if (statusFilter !== 'active' || searchQ) return '';
      const sortQ = (a, b) =>
        (PRIO_ORD[a.priority] ?? 9) - (PRIO_ORD[b.priority] ?? 9) ||
        String(a.id).localeCompare(String(b.id), undefined, { numeric: true });
      const pendingList = Object.values(nodes).filter(n => n.status === 'pending').sort(sortQ);
      const pausedList = Object.values(nodes)
        .filter(n => n.status === 'paused' && childrenOf(nodes, n.id).length === 0)
        .sort(sortQ);
      const totalQ = pendingList.length + pausedList.length;
      if (!totalQ) return '';
      const renderRow = n => {
        const parent = n.parent_id && nodes[n.parent_id] ? nodes[n.parent_id] : null;
        const parentHtml = parent ? `<span class="upnext-parent" title="所属主干：${esc(parent.id)} ${esc(parent.title)}">归属 ${esc(parent.id)}</span>` : '';
        const chkItems = n.checklist || [];
        let chkHtml = '';
        if (chkItems.length) {
          const passed = chkItems.filter(c => CHECK_DONE_STATUSES.has(c.status)).length;
          const open = isChecklistOpen(n);
          chkHtml = `<button type="button" class="chk-mini${passed === chkItems.length ? ' all-pass' : ''}" data-toggle-chk="${esc(n.id)}" aria-expanded="${open ? 'true' : 'false'}" title="点击展开/收起门禁明细">门禁 ${passed}/${chkItems.length} <span class="chk-caret">${open ? '▴' : '▾'}</span></button>`;
        }
        const depHtml = renderDepBadge(nodes, n);
        const trigHtml = renderTriggerChip(n);
        const modelHtml = renderModelChip(n);
        const chkBody = renderChkInline(n);
        const metaChips = [parentHtml, chkHtml, depHtml, trigHtml, modelHtml].filter(Boolean).join('');
        const metaRow = metaChips ? `<div class="upnext-meta">${metaChips}</div>` : '';
        return `<li class="upnext-row-wrap"><div class="upnext-row${n.id === selectedId ? ' selected' : ''}" data-select="${esc(n.id)}">` +
          `<div class="upnext-top"><span class="upnext-left"><span class="pill prio-${esc(n.priority)}">${esc(n.priority)}</span><span class="node-id">${esc(n.id)}</span><span class="upnext-name">${esc(n.title)}</span></span>` +
          `<span class="upnext-status"><span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span></span></div>` +
          `${metaRow}</div>${chkBody}</li>`;
      };
      const groups = [];
      if (pendingList.length) {
        groups.push(
          `<div class="upnext-group">` +
          `<div class="upnext-group-lbl">即将开展（pending）<span class="upnext-cnt">${pendingList.length}</span></div>` +
          `<ul class="upnext-list">${pendingList.map(renderRow).join('')}</ul></div>`
        );
      }
      if (pausedList.length) {
        groups.push(
          `<div class="upnext-group">` +
          `<div class="upnext-group-lbl is-paused">待命暂停（paused）<span class="upnext-cnt">${pausedList.length}</span></div>` +
          `<ul class="upnext-list">${pausedList.map(renderRow).join('')}</ul></div>`
        );
      }
      return `<div class="upnext-tray">` +
        `<div class="upnext-head">` +
        `<span class="upnext-title">即将开展 / 待命队列 <span class="upnext-cnt">${totalQ}</span></span>` +
        `<button type="button" class="upnext-more" data-set-filter="queued">切换到完整「待办/暂停」 →</button>` +
        `</div>${groups.join('')}</div>`;
    }

    const treeHtml = buildBranch(null, false);
    if (treeHtml) {
      rootEl.innerHTML = treeHtml + buildUpNextTray();
    } else if (totalNodes === 0) {
      rootEl.innerHTML = '<div class="empty-hint">任务树为空，使用 tt add 添加首个任务节点</div>';
    } else {
      const actions = [];
      if (searchQ) actions.push('<button type="button" class="act-btn" data-clear-search="1">清空搜索</button>');
      if (statusFilter !== 'queued' && cnts.queued > 0) actions.push(`<button type="button" class="act-btn" data-set-filter="queued">查看待办/暂停 (${cnts.queued})</button>`);
      if (statusFilter !== 'done' && cnts.done > 0) actions.push(`<button type="button" class="act-btn" data-set-filter="done">查看已完成 (${cnts.done})</button>`);
      if (statusFilter !== 'all') actions.push(`<button type="button" class="act-btn" data-set-filter="all">查看全部 (${cnts.all})</button>`);
      const fltLabel = FILTER_ZH[statusFilter] || statusFilter;
      rootEl.innerHTML = `<div class="empty-state">` +
        `<div class="empty-state-title">当前「${esc(fltLabel)}」视图无匹配任务${searchQ ? `（关键词：${esc(searchQ)}）` : ''}</div>` +
        `<div class="empty-state-meta">总计 ${totalNodes} 个节点：运行中 ${cnts.active} · 待办/暂停 ${cnts.queued} · 已完成 ${cnts.done}</div>` +
        `<div class="empty-state-actions">${actions.join('')}</div></div>`;
    }

    const countEl = document.getElementById('tree-count');
    if (archivedCount > 0) {
      countEl.textContent = `展开 ${visibleCount} 个 · 已折叠归档 ${archivedCount} 个 / 共 ${totalNodes} 个节点`;
    } else if (contextCount > 0) {
      countEl.textContent = `匹配 ${matchedCount} 个 + ${contextCount} 个父路径 / 共 ${totalNodes} 个节点`;
    } else {
      countEl.textContent = `显示 ${visibleCount} / ${totalNodes} 个节点`;
    }
  }

  function renderDetail(nodes, id, activeId) {
    const el = document.getElementById('detail-body');
    const tabIdEl = document.getElementById('tab-detail-id');
    const n = id && nodes[id];
    if (!n) {
      if (tabIdEl) tabIdEl.textContent = '';
      el.innerHTML = '<div class="empty-hint">点击左侧任意任务节点查看详情、检查点与验收证据</div>';
      return;
    }
    if (tabIdEl) tabIdEl.textContent = n.id;
    const inboxNode = document.getElementById('inbox-node');
    if (inboxNode && !inboxNode.matches(':focus')) {
      const prevNode = inboxNode.value;
      inboxNode.value = n.id;
      if (prevNode !== n.id) refreshInboxRoutePreview(n.id);
    }

    const pushBtn = (!isStatic && n.id !== activeId && n.status !== 'done' && n.status !== 'cancelled')
      ? `<button type="button" class="detail-push-btn" data-push="${esc(n.id)}">${SVG_PLAY}<span>切为当前焦点</span></button>`
      : '';
    const prioSel = !isStatic
      ? `<select id="detail-prio" class="detail-select" data-prio-node="${esc(n.id)}" aria-label="调整节点优先级">` +
        ['P0', 'P1', 'P2', 'P3'].map(p => `<option value="${p}"${p === n.priority ? ' selected' : ''}>优先级 ${p}</option>`).join('') +
        `</select>`
      : '';
    const noteJumpBtn = !isStatic ? `<button type="button" class="act-btn" data-open-inbox="${esc(n.id)}">写异步批注</button>` : '';
    const detailActionsHtml = (pushBtn || prioSel || noteJumpBtn)
      ? `<div class="detail-actions">${pushBtn}${prioSel}${noteJumpBtn}</div>`
      : '';
    const focusTag = n.id === activeId ? '<span class="pill pill-focus"><span class="focus-dot"></span>当前焦点</span>' : '';

    const tagsHtml = (n.tags || []).length
      ? `<div class="detail-section"><div class="tag-list">${n.tags.map(t => `<span class="tag-chip">#${esc(t)}</span>`).join('')}</div></div>`
      : '';

    const summaryHtml = n.summary
      ? `<div class="detail-section"><div class="kv-lbl">任务说明</div><div class="detail-prose">${esc(n.summary)}</div></div>`
      : '';

    const blockedHtml = n.blocked_reason
      ? `<div class="detail-section"><div class="kv-lbl">阻塞原因</div><div class="blocked-box">${esc(n.blocked_reason)}</div></div>`
      : '';

    const trigBy = n.metadata && n.metadata.trigger_by;
    const trigRule = n.metadata && n.metadata.trigger_rule;
    const triggerDetailHtml = (trigBy || trigRule)
      ? `<div class="detail-section"><div class="kv-lbl">⚡ 触发主体与唤醒条件</div><div class="trigger-box">` +
        (trigBy ? `<div><strong>由谁触发：</strong>${esc(trigBy)}</div>` : '') +
        (trigRule ? `<div><strong>触发条件：</strong>${esc(trigRule)}</div>` : '') +
        `</div></div>`
      : '';

    const depsHtml = (n.depends_on || []).length
      ? `<div class="detail-section"><div class="kv-lbl">前置依赖</div><div class="tag-list">${n.depends_on.map(d => {
          const dn = nodes[d];
          const met = isTerminal(dn);
          const stTxt = dn ? (ST_ZH[dn.status] || dn.status) : '未知';
          return `<button type="button" class="dep-chip${met ? ' dep-met' : ''}" data-jump-node="${esc(d)}" title="${esc(dn ? dn.title : d)}">${met ? '✓ ' : '⏳ '}${esc(d)} · ${esc(stTxt)}</button>`;
        }).join('')}</div></div>`
      : '';

    const cp = n.checkpoint
      ? `<div class="detail-section"><div class="kv-lbl"><span>现场快照 (Checkpoint)</span>${n.checkpoint.saved_at ? `<span class="mono" style="font-weight:400">${esc(fmtLocalTime(n.checkpoint.saved_at))}</span>` : ''}</div><div class="cp-box">` +
        `<div><strong>进度：</strong>${esc(n.checkpoint.summary || '—')}</div>` +
        (n.checkpoint.next_action ? `<div><strong>恢复下一步：</strong>${esc(n.checkpoint.next_action)}</div>` : '') +
        `</div></div>`
      : '';

    const nodeHandles = (n.async_handles || []).filter(h => h.status === 'running' || h.status === 'waiting');
    const handlesHtml = nodeHandles.length
      ? `<div class="detail-section"><div class="kv-lbl"><span>节点异步句柄</span><span class="mono">${nodeHandles.length}</span></div>` +
        nodeHandles.map(h => {
          const tags = [];
          if (h.pid != null) tags.push(`<span class="owner-tag mono">PID ${esc(h.pid)}</span>`);
          if (h.lease_minutes != null) tags.push(`<span class="owner-tag mono">TTL ${esc(h.lease_minutes)}m</span>`);
          if (h.heartbeat_file) tags.push(`<span class="owner-tag mono" title="${esc(h.heartbeat_file)}">HB</span>`);
          return `<div class="ev-item"><div class="handle-top-row"><span class="handle-chip"><span class="handle-chip-kind">${esc(h.kind)}</span><span>${esc(h.status)}</span></span>${tags.join('')}</div>` +
            `<div class="handle-title">${esc(h.label)}</div>` +
            (h.ref ? `<div class="stack-meta">${renderRef(h.ref)}</div>` : '') + `</div>`;
        }).join('') + `</div>`
      : '';

    const cl = (n.checklist || []).length
      ? `<div class="detail-section"><div class="kv-lbl"><span>验收门禁清单 (Checklist Gate)</span><span class="mono">${n.checklist.filter(c => CHECK_DONE_STATUSES.has(c.status)).length}/${n.checklist.length}</span></div><div class="res-grid">` +
        n.checklist.map(c => {
          const isDone = CHECK_DONE_STATUSES.has(c.status);
          const stCls = isDone ? 'done' : (c.status === 'fail' ? 'blocked' : 'pending');
          const stZh = CHK_ST_ZH[c.status] || c.status;
          return `<div class="res-row"><div><span class="chk-glyph">${checkGlyph(c.status)}</span> <strong>${esc(c.label)}</strong> <span class="pill st-${stCls}">${esc(stZh)}</span> <code class="ref-code">${esc(c.key)}</code>${c.note ? `<div class="stack-meta">${esc(c.note)}</div>` : ''}</div></div>`;
        }).join('') + `</div></div>`
      : '';

    const ownKids = childrenOf(nodes, n.id);
    const pathScopeId = ownKids.length >= 2 ? n.id : (n.parent_id && childrenOf(nodes, n.parent_id).length >= 2 ? n.parent_id : null);
    const pathScopeNode = pathScopeId ? nodes[pathScopeId] : null;
    const pathStepsDetailHtml = pathScopeId
      ? `<div class="detail-section"><div class="kv-lbl"><span>${pathScopeId === n.id ? '本路径全部步骤' : `同路径全部步骤（${esc(pathScopeId)} ${esc(pathScopeNode ? pathScopeNode.title : '')}）`}</span><span class="mono">${childrenOf(nodes, pathScopeId).length} 步</span></div>${renderPathStepsHtml(nodes, pathScopeId, n.id)}</div>`
      : '';

    const ac = (n.acceptance_criteria || []).length
      ? `<div class="detail-section"><div class="kv-lbl">验收门禁 (Completion Criteria)</div><ul class="ac-list">` +
        n.acceptance_criteria.map(c => `<li>${esc(c)}</li>`).join('') + `</ul></div>`
      : '';

    const ev = (n.evidence || []).length
      ? `<div class="detail-section"><div class="kv-lbl">已附证据 (Evidence)</div>` +
        n.evidence.map(e => `<div class="ev-item">${esc(e.note)}${e.ref ? ' ' + renderRef(e.ref) : ''}</div>`).join('') + `</div>`
      : '';

    const latestIso = latestProgressIso(nodes, n.id);
    const detailUpdHtml = latestIso
      ? `<span class="detail-updated" title="创建：${esc(fmtLocalWithTz(n.created_at))}&#10;最新进度：${esc(fmtLocalWithTz(latestIso))}">${SVG_CLOCK}<span>${esc(fmtShortTime(latestIso))}</span></span>`
      : '';
    el.innerHTML =
      `<div class="detail-header">` +
      `<div class="detail-top-meta"><span class="detail-id-pill">${esc(n.id)}</span><span class="pill prio-${esc(n.priority)}">${esc(n.priority)}</span><span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span>${focusTag}${renderModelChip(n)}<span class="owner-tag">${esc(n.owner)}</span>${detailUpdHtml}</div>` +
      `<h2 class="detail-title-h2">${esc(n.title)}</h2>` +
      detailActionsHtml +
      `</div>` +
      tagsHtml + summaryHtml + blockedHtml + triggerDetailHtml + depsHtml + cp + handlesHtml + cl + pathStepsDetailHtml + ac + ev;
  }
  function renderInbox(tree) {
    const notes = (tree.human_inbox || []).slice().reverse();
    const unreadCnt = notes.filter(n => !n.acked).length;
    const badge = document.getElementById('inbox-cnt');
    if (badge) {
      badge.textContent = unreadCnt > 0 ? String(unreadCnt) : String(notes.length);
      badge.className = 'tab-badge mono' + (unreadCnt > 0 ? ' has-unread' : '');
      badge.title = `${unreadCnt} 条未读 / 共 ${notes.length} 条批注`;
    }
    const listEl = document.getElementById('inbox-list');
    listEl.innerHTML = notes.length
      ? notes.slice(0, 30).map(n =>
          `<div class="note-item ${n.acked ? '' : 'unread'}">` +
          `<div class="note-head"><strong>${esc(n.note_id)}</strong><span class="owner-tag">${esc(n.action)}</span>` +
          (n.node_id ? `<button type="button" class="dep-chip" data-jump-node="${esc(n.node_id)}">${esc(n.node_id)}</button>` : '<span class="owner-tag mono">ROOT</span>') +
          ((n.target_agent_name || n.target_agent_id) ? `<span class="owner-tag" title="路由目标 Agent">→ ${esc(n.target_agent_name || n.target_agent_id)}</span>` : '') +
          `<span class="pill ${n.acked ? 'st-done' : 'st-in_progress'}" style="margin-left:auto">${n.acked ? '已消费' : '待读取'}</span></div>` +
          `<div class="note-body">${esc(n.text)}</div>` +
          `<div class="note-meta mono" title="UTC: ${esc(n.created_at)}">${esc(n.author)} · ${esc(fmtLocalTime(n.created_at))}</div></div>`
        ).join('')
      : '<div class="empty-hint">暂无人类异步批注。在下方写下指令或提醒，Agent 下一轮会自动消费执行。</div>';
  }

  function renderTelemetry(tree, resume) {
    const handles = resume.running_handles || [];
    const exts = tree.extensions || {};
    const extKeys = Object.keys(exts);
    const hasAlert = extKeys.some(k => (exts[k] || {}).status === 'alert');

    const tabBadge = document.getElementById('tab-telemetry-cnt');
    if (tabBadge) {
      tabBadge.textContent = String(handles.length);
      tabBadge.className = 'tab-badge mono' + (hasAlert ? ' has-alert' : '');
      tabBadge.title = hasAlert ? `${handles.length} 个运行中句柄 · 存在告警扩展` : `${handles.length} 个运行中句柄`;
    }

    document.getElementById('sec-handles-cnt').textContent = String(handles.length);
    document.getElementById('handles-list').innerHTML = handles.length
      ? handles.map(h => {
          const tags = [];
          if (h.pid != null) tags.push(`<span class="owner-tag mono">PID ${esc(h.pid)}</span>`);
          if (h.lease_minutes != null) tags.push(`<span class="owner-tag mono">TTL ${esc(h.lease_minutes)}m</span>`);
          if (h.heartbeat_file) tags.push(`<span class="owner-tag mono" title="${esc(h.heartbeat_file)}">HB</span>`);
          return `<div class="handle-item" data-jump-node="${esc(h.node_id)}">` +
            `<div class="handle-top-row"><span class="handle-chip"><span class="handle-chip-kind">${esc(h.kind)}</span><span>${esc(h.status)}</span></span>${tags.join('')}<span class="owner-tag mono" style="margin-left:auto">${esc(h.node_id)}</span></div>` +
            `<div class="handle-title">${esc(h.label)}</div>` +
            `<div class="stack-meta">归属：${esc(h.node_title || h.node_id)}${h.ref ? ' · ' + renderRef(h.ref) : ''}</div></div>`;
        }).join('')
      : '<div class="empty-hint">暂无运行中的后台异步句柄</div>';

    const frames = [];
    if (resume.active) {
      frames.push({
        top: true, id: resume.active.id, title: resume.active.title, priority: resume.active.priority,
        reason: '当前焦点', checkpoint: (resume.active.checkpoint || {}).summary || '',
        next_action: (resume.active.checkpoint || {}).next_action || ''
      });
    }
    (resume.suspended_stack || []).forEach(s => frames.push(Object.assign({ top: false }, s)));
    document.getElementById('sec-stack-cnt').textContent = String(frames.length);
    document.getElementById('stack-list').innerHTML = frames.length
      ? frames.map((f, i) =>
          `<div class="stack-frame ${f.top ? 'top' : 'suspended'}" data-jump-node="${esc(f.id)}">` +
          `<div class="handle-top-row"><span class="pill ${f.top ? 'st-in_progress' : 'st-preempted'}">${f.top ? 'TOP' : '挂起 #' + i}</span>` +
          `<span class="pill prio-${esc(f.priority)}">${esc(f.priority)}</span><span class="node-id">${esc(f.id)}</span></div>` +
          `<div class="handle-title">${esc(f.title)}</div>` +
          (f.reason ? `<div class="stack-meta">原因：${esc(f.reason)}</div>` : '') +
          (f.checkpoint ? `<div class="stack-meta">现场快照：${esc(f.checkpoint)}</div>` : '') +
          (f.next_action ? `<div class="stack-meta">恢复下一步：${esc(f.next_action)}</div>` : '') +
          `</div>`
        ).join('')
      : '<div class="empty-hint">当前焦点栈为空</div>';

    document.getElementById('sec-exts-cnt').textContent = String(extKeys.length);
    const extWrap = document.getElementById('ext-panels');
    extWrap.innerHTML = extKeys.length
      ? extKeys.map(k => {
          const panel = exts[k] || {};
          const title = panel.title || k;
          const badge = panel.badge || '';
          const st = panel.status || '';
          const dotCls = st === 'alert' ? 'tone-alert' : (st === 'warn' || st === 'warning' ? 'tone-warn' : (st === 'ok' ? 'tone-ok' : ''));
          const bannerCls = st === 'alert' ? 'overdue' : (st === 'warn' || st === 'warning' ? 'warn' : (st === 'ok' ? 'ok' : ''));
          const banner = panel.banner ? `<div class="audit-banner ${bannerCls}">${esc(panel.banner)}</div>` : '';
          const items = Array.isArray(panel.items) && panel.items.length
            ? '<div class="res-grid">' + panel.items.map(it => {
                const rowCls = it.tone ? 'res-' + esc(it.tone) : '';
                const rawIds = Array.isArray(it.node_ids) ? it.node_ids : (it.node_id ? [it.node_id] : []);
                const nodesMap = tree.nodes || {};
                const nodeLinks = rawIds.length
                  ? '<div class="ext-node-links">' + rawIds.map(nid => {
                      const tn = nodesMap[nid];
                      if (!tn) return `<span class="ext-node-pill mono">${esc(nid)}</span>`;
                      const stZh = ST_ZH[tn.status] || tn.status;
                      const mRaw = tn.metadata && (tn.metadata.model || tn.metadata.worker_model);
                      const mShort = mRaw ? String(mRaw).replace(/^Gemini\s+/i, '').replace(/\s*\((High|Medium|Low|XHigh)\)/i, ' $1') : '';
                      const liveH = (tn.async_handles || []).filter(h => h.status === 'running' || h.status === 'waiting').length;
                      const hBadge = liveH > 0 ? `<span class="ext-node-live" title="${liveH} 个运行中 Agent/句柄">●${liveH}</span>` : '';
                      const mBadge = mShort ? `<span class="ext-node-model">${esc(mShort)}</span>` : '';
                      return `<button type="button" class="ext-node-pill st-${esc(tn.status)}" data-jump-node="${esc(nid)}" title="${esc(nid)} · ${esc(tn.title)}（${esc(stZh)}${mRaw ? ' · ' + esc(mRaw) : ''}${liveH ? ' · ' + liveH + ' 运行中' : ''}）">` +
                        `<span class="mono">${esc(nid)}</span><span>${esc(stZh)}</span>${mBadge}${hBadge}</button>`;
                    }).join('') + '</div>'
                  : '';
                return `<div class="res-row ${rowCls}"><div class="res-row-body"><strong>${esc(it.label || '')}</strong>${it.tag ? ` <span class="owner-tag">${esc(it.tag)}</span>` : ''}${it.detail ? `<div class="stack-meta">${esc(it.detail)}</div>` : ''}${nodeLinks}</div></div>`;
              }).join('') + '</div>'
            : '';
          return `<div class="ext-block" id="ext-panel-${esc(safeDomId(k))}">` +
            `<div class="ext-block-head"><span class="ext-block-title"><span class="ribbon-dot ${dotCls}" aria-hidden="true"></span><span>${esc(title)}</span></span>${badge ? `<span class="sec-meta mono">${esc(badge)}</span>` : ''}</div>` +
            `<div class="ext-block-body">${banner}${items || (!banner ? '<div class="stack-meta">无更多条项</div>' : '')}</div></div>`;
        }).join('')
      : '<div class="empty-hint">未挂载外部扩展面板</div>';
  }
  function setAgentsMsg(text, isErr) {
    const el = document.getElementById('agents-action-msg');
    if (!el) return;
    el.className = 'agents-toolbar-status' + (isErr ? ' err' : '');
    el.textContent = text || '';
  }

  function renderAgentsRibbon() {
    const cnt = agentsState.counts || {};
    const managed = Number(cnt.managed || 0);
    const alive = Number(cnt.watcher_alive || 0);
    const disc = Number(cnt.discovered || 0);
    const dot = document.getElementById('ribbon-agents-dot');
    const val = document.getElementById('ribbon-agents-val');
    const discEl = document.getElementById('ribbon-agents-discovered');
    const tabBadge = document.getElementById('tab-agents-cnt');
    if (isStatic) {
      if (val) val.textContent = '静态快照（只读）';
      if (tabBadge) tabBadge.textContent = '0';
      return;
    }
    if (dot) dot.className = 'ribbon-dot ' + (alive > 0 ? 'tone-ok' : (disc > 0 ? 'tone-warn' : ''));
    if (val) {
      val.textContent = `${managed} 已纳管 · ${alive} 监听在线`;
      val.title = `${managed} 个已纳管 Agent · ${alive} 个 0-Token 监听在线${disc ? ` · ${disc} 个待纳管窗口` : ''}`;
    }
    if (discEl) {
      if (disc > 0) {
        discEl.hidden = false;
        discEl.textContent = `+${disc} 待纳管`;
      } else {
        discEl.hidden = true;
      }
    }
    if (tabBadge) {
      tabBadge.textContent = String(managed);
      tabBadge.className = 'tab-badge mono' + (disc > 0 ? ' has-warn' : '');
      tabBadge.title = `${managed} 已纳管 · ${alive} 监听在线${disc ? ` · ${disc} 待纳管` : ''}`;
    }
  }

  function renderAgentBindForm(ag, isAdopt) {
    const prefixes = (ag.owned_doc_prefixes || []).join(', ');
    const nodes = (ag.owned_nodes || []).join(', ');
    return `<form class="agent-inline-form" data-agent-bind-form="${esc(ag.agent_id)}">` +
      `<div class="agent-form-grid">` +
      `<label class="agent-form-field"><span>管辖文档前缀（逗号分隔）</span>` +
      `<input type="text" name="owned_doc_prefixes" value="${esc(prefixes)}" placeholder="如 series/, guides/"></label>` +
      `<label class="agent-form-field"><span>管辖任务节点（逗号分隔）</span>` +
      `<input type="text" name="owned_nodes" value="${esc(nodes)}" placeholder="如 T-10, T-11"></label>` +
      `<label class="agent-form-field"><span>职责角色 (role)</span>` +
      `<input type="text" name="role" value="${esc(ag.role || '')}" placeholder="如 docs-owner / coordinator"></label>` +
      `<label class="agent-form-check"><input type="checkbox" name="is_default_coordinator"${ag.is_default_coordinator ? ' checked' : ''}><span>设为默认主控 (is_default_coordinator)</span></label>` +
      `</div><div class="agent-form-foot">` +
      `<button type="button" class="act-btn" data-agent-cancel-form="1">取消</button>` +
      `<button type="submit" class="primary-btn">${isAdopt ? '确认纳管并保存' : '保存绑定'}</button>` +
      `</div></form>`;
  }

  function renderAgentDispatchForm(ag) {
    return `<form class="agent-inline-form" data-agent-dispatch-form="${esc(ag.agent_id)}">` +
      `<div class="agent-form-grid">` +
      `<label class="agent-form-field"><span>协作消息</span>` +
      `<textarea name="message" rows="2" required placeholder="输入要派发给 ${esc(ag.display_name || ag.agent_id)} 的协作指令…"></textarea></label>` +
      `<div class="inbox-row">` +
      `<select name="kind" aria-label="事件类型"><option value="request">request</option><option value="handoff">handoff</option><option value="notify">notify</option><option value="feedback">feedback</option></select>` +
      `<input type="text" name="node_id" value="${esc(selectedId || '')}" placeholder="可选关联节点 ID">` +
      `</div></div><div class="agent-form-foot">` +
      `<button type="button" class="act-btn" data-agent-cancel-form="1">取消</button>` +
      `<button type="submit" class="primary-btn">发送协作事件</button>` +
      `</div></form>`;
  }

  function renderAgentsPanel() {
    const managedEl = document.getElementById('managed-agents-list');
    const discEl = document.getElementById('discovered-agents-list');
    const evEl = document.getElementById('agent-events-list');
    if (!managedEl || !discEl || !evEl) return;
    if (isStatic) {
      managedEl.innerHTML = '<div class="empty-hint">静态快照只读（运行 tt serve 查看实时托管 Agent 与路由）</div>';
      discEl.innerHTML = '<div class="empty-hint">静态快照不可扫描工作空间窗口</div>';
      evEl.innerHTML = '<div class="empty-hint">暂无协作事件</div>';
      return;
    }
    const all = agentsState.agents || [];
    const managed = all.filter(a => a && a.managed);
    const discovered = all.filter(a => a && !a.managed);
    document.getElementById('sec-managed-cnt').textContent = String(managed.length);
    document.getElementById('sec-discovered-cnt').textContent = String(discovered.length);

    managedEl.innerHTML = managed.length ? managed.map(ag => {
      const kindLbl = AGENT_KIND_ZH[ag.kind] || ag.kind || '外部';
      const rs = fmtRunState(ag.run_state);
      const isRun = rs.toUpperCase() === 'RUNNING';
      const watcherHtml = ag.watcher_alive
        ? `<span class="agent-watcher-pill is-alive"><span class="agent-watcher-dot"></span>监听在线 PID ${esc(ag.watcher_pid)}</span>`
        : `<span class="agent-watcher-pill"><span class="agent-watcher-dot"></span>未挂监听</span>`;
      const modelChip = ag.model ? renderModelChip({ metadata: { model: ag.model } }) : '';
      const defPill = ag.is_default_coordinator ? '<span class="agent-default-pill">默认主控</span>' : '';
      const rsPill = rs ? `<span class="agent-state-pill${isRun ? ' is-running' : ''}">${esc(rs)}</span>` : '';
      const metaBits = [
        ag.role ? `<span class="owner-tag">${esc(ag.role)}</span>` : '',
        ag.conversation_id ? `<span class="mono" title="conversation_id: ${esc(ag.conversation_id)}">conv:${esc(ag.conversation_id.slice(0, 8))}</span>` : ''
      ].filter(Boolean).join('');
      const prefChips = (ag.owned_doc_prefixes || []).map(p => `<span class="agent-prefix-chip" title="管辖文档前缀">${esc(p)}</span>`).join('');
      const nodeChips = (ag.owned_nodes || []).map(nid => `<button type="button" class="dep-chip" data-jump-node="${esc(nid)}" title="跳转至节点 ${esc(nid)}">${esc(nid)}</button>`).join('');
      const chipsHtml = (prefChips || nodeChips) ? `<div class="agent-chips-row">${prefChips}${nodeChips}</div>` : '';
      const formHtml = openBindAgentId === ag.agent_id
        ? renderAgentBindForm(ag, false)
        : (openDispatchAgentId === ag.agent_id ? renderAgentDispatchForm(ag) : '');
      return `<article class="agent-card${ag.is_default_coordinator ? ' is-default' : ''}">` +
        `<div class="agent-card-head"><span class="agent-name">${esc(ag.display_name || ag.agent_id)}</span>` +
        `<span class="node-id">${esc(ag.agent_id)}</span>` +
        `<span class="agent-kind-pill kind-${esc(ag.kind || 'external')}">${esc(kindLbl)}</span>` +
        `${defPill}${modelChip}${rsPill}${watcherHtml}</div>` +
        (metaBits ? `<div class="agent-meta-row">${metaBits}</div>` : '') +
        `${chipsHtml}` +
        `<div class="agent-actions">` +
        `<button type="button" class="act-btn" data-agent-toggle-bind="${esc(ag.agent_id)}">编辑绑定</button>` +
        `<button type="button" class="act-btn" data-agent-toggle-dispatch="${esc(ag.agent_id)}">派发协作</button>` +
        `<button type="button" class="act-btn" data-agent-copy-listen="${esc(ag.agent_id)}">复制监听命令</button>` +
        `</div>${formHtml}</article>`;
    }).join('') : '<div class="empty-hint">暂无已纳管 Agent。可点击下方「一键纳管」或运行 tt agent register --self 注册。</div>';

    discEl.innerHTML = discovered.length ? discovered.map(ag => {
      const rs = fmtRunState(ag.run_state);
      const shortCid = ag.conversation_id ? ag.conversation_id.slice(0, 10) : ag.agent_id;
      const seen = ag.last_seen_at ? fmtShortTime(ag.last_seen_at) : '';
      const formHtml = openAdoptAgentId === ag.agent_id ? renderAgentBindForm(ag, true) : '';
      return `<article class="agent-card is-discovered">` +
        `<div class="agent-card-head"><span class="agent-name">${esc(ag.display_name || ag.agent_id)}</span>` +
        `<span class="node-id" title="${esc(ag.conversation_id || ag.agent_id)}">${esc(shortCid)}</span>` +
        (rs ? `<span class="agent-state-pill${rs.toUpperCase() === 'RUNNING' ? ' is-running' : ''}">${esc(rs)}</span>` : '') +
        (seen ? `<span class="agent-ev-time mono" title="${esc(fmtLocalWithTz(ag.last_seen_at))}">${esc(seen)}</span>` : '') +
        `</div><div class="agent-actions">` +
        `<button type="button" class="primary-btn ui-update-btn" data-agent-toggle-adopt="${esc(ag.agent_id)}">一键纳管</button>` +
        `<button type="button" class="act-btn" data-agent-delete="${esc(ag.agent_id)}">忽略</button>` +
        `</div>${formHtml}</article>`;
    }).join('') : '<div class="empty-hint">暂无未纳管的同工作空间窗口（点击右上角「扫描工作空间窗口」可即时发现）。</div>';

    const evList = (agentEvents || []).slice(-15).reverse();
    document.getElementById('sec-agent-events-cnt').textContent = String(evList.length);
    evEl.innerHTML = evList.length ? evList.map(ev => {
      const stCls = ev.status === 'done' ? 'st-done' : (ev.status === 'claimed' ? 'st-in_progress' : (ev.status === 'failed' ? 'st-blocked' : 'st-pending'));
      const nodeChip = ev.node_id ? `<button type="button" class="dep-chip" data-jump-node="${esc(ev.node_id)}">${esc(ev.node_id)}</button>` : '';
      return `<div class="agent-ev-card"><div class="agent-ev-head">` +
        `<span class="node-id">${esc(ev.event_id)}</span>` +
        `<span class="agent-ev-route">${esc(ev.from_agent || 'human')} → ${esc(ev.to_agent)}</span>` +
        `${nodeChip}<span class="pill ${stCls}">${esc(EVENT_ST_ZH[ev.status] || ev.status)}</span>` +
        `<span class="agent-ev-time mono">${esc(fmtShortTime(ev.updated_at || ev.created_at))}</span></div>` +
        `<div class="agent-ev-msg">${esc(ev.message)}</div>` +
        (ev.result ? `<div class="agent-ev-res">回执：${esc(ev.result)}</div>` : '') +
        `</div>`;
    }).join('') : '<div class="empty-hint">暂无跨 Agent 协作事件</div>';
  }

  function syncInboxTargetSelect() {
    const sel = document.getElementById('inbox-target-agent');
    const preview = document.getElementById('inbox-route-preview');
    const bar = document.getElementById('inbox-route-bar');
    if (!sel || !preview) return;
    const managed = (agentsState.agents || []).filter(a => a && a.managed);
    if (bar) bar.hidden = isStatic;
    const prevVal = sel.value || '';
    const rt = inboxRouteInfo.route || null;
    const autoName = (rt && (rt.display_name || rt.agent_id)) || (managed.length ? '未匹配默认' : '默认收件箱');
    sel.innerHTML = `<option value="">自动路由（${esc(autoName)}）</option>` +
      managed.map(a => `<option value="${esc(a.agent_id)}">${esc(a.display_name || a.agent_id)}</option>`).join('');
    if (prevVal && managed.some(a => a.agent_id === prevVal)) sel.value = prevVal;
    const chosen = sel.value ? managed.find(a => a.agent_id === sel.value) : null;
    if (chosen) {
      preview.textContent = `将直达：${chosen.display_name || chosen.agent_id}（手动改派）`;
      preview.title = `已手动改派至 ${chosen.agent_id}`;
    } else if (rt && rt.agent_id) {
      preview.textContent = `将直达：${rt.display_name || rt.agent_id}`;
      preview.title = `匹配规则：${rt.matched_by || 'auto'}`;
    } else {
      preview.textContent = managed.length ? '将直达：默认收件箱（无匹配归属）' : '将直达：默认收件箱（尚未纳管 Agent）';
      preview.title = '';
    }
  }

  async function refreshInboxRoutePreview(nodeIdOpt) {
    if (isStatic) return;
    const inp = document.getElementById('inbox-node');
    const nid = (nodeIdOpt != null ? String(nodeIdOpt) : (inp ? inp.value : '')).trim();
    try {
      const q = nid ? '?node_id=' + encodeURIComponent(nid) : '';
      const r = await fetch('/api/agents/route' + q, { cache: 'no-store' });
      if (!r.ok) return;
      const data = await r.json();
      inboxRouteInfo = { node_id: nid, route: (data && (data.node_route || data.route)) || null };
      syncInboxTargetSelect();
    } catch (_) {}
  }

  async function loadAgentsData(force) {
    if (isStatic) {
      renderAgentsRibbon();
      renderAgentsPanel();
      syncInboxTargetSelect();
      return;
    }
    try {
      const [ra, re] = await Promise.all([
        fetch('/api/agents', { cache: 'no-store' }),
        fetch('/api/agent-events?limit=15', { cache: 'no-store' })
      ]);
      if (ra.ok) {
        const da = await ra.json();
        if (da && Array.isArray(da.agents)) {
          agentsState = { agents: da.agents, counts: da.counts || {} };
        }
      }
      if (re.ok) {
        const de = await re.json();
        if (de && Array.isArray(de.events)) agentEvents = de.events;
      }
      const sig = JSON.stringify({ a: agentsState, e: agentEvents });
      renderAgentsRibbon();
      if (force || sig !== lastAgentsSig) {
        lastAgentsSig = sig;
        if (!hasOpenAgentForm()) renderAgentsPanel();
        syncInboxTargetSelect();
        refreshInboxRoutePreview();
      }
    } catch (_) {}
  }

  async function copyText(str) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(str);
      return;
    }
    const ta = document.createElement('textarea');
    ta.value = str;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
  }

  function switchTab(nextTab, scrollTargetId) {
    if (!VALID_TABS.has(nextTab)) return;
    activeTab = nextTab;
    document.querySelectorAll('#inspector-tabs .seg-tab').forEach(btn => {
      const isAct = btn.getAttribute('data-tab') === activeTab;
      btn.classList.toggle('active', isAct);
      btn.setAttribute('aria-selected', isAct ? 'true' : 'false');
    });
    ['detail', 'inbox', 'telemetry', 'agents'].forEach(t => {
      const panel = document.getElementById('panel-' + t);
      if (!panel) return;
      const isAct = t === activeTab;
      panel.hidden = !isAct;
      panel.classList.toggle('active', isAct);
    });
    if (activeTab === 'agents' && !isStatic) loadAgentsData(false);
    if (activeTab === 'inbox' && !isStatic) refreshInboxRoutePreview();
    if (scrollTargetId) {
      requestAnimationFrame(() => {
        const target = document.getElementById(scrollTargetId);
        if (!target) return;
        target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        if (target.classList.contains('ext-block')) {
          target.classList.remove('highlight');
          void target.offsetWidth;
          target.classList.add('highlight');
          setTimeout(() => target.classList.remove('highlight'), 1400);
        }
      });
    }
  }

  function render() {
    if (!payload || !payload.tree) return;
    const tree = payload.tree;
    const resume = payload.resume || {};
    const nodes = tree.nodes || {};
    buildRenderIndex(nodes);
    if (!selectedId || !nodes[selectedId]) {
      const firstActive = Object.values(nodes).find(n => ACTIVE_STATUSES.has(n.status));
      selectedId = tree.active_node_id || (firstActive && firstActive.id) || Object.keys(nodes)[0] || null;
    }
    const cnts = syncFilterTabs(nodes);
    renderTopbar(tree, resume);
    renderRibbon(tree, resume);
    renderTree(tree, payload.rollups || {}, cnts);
    renderDetail(nodes, selectedId, tree.active_node_id);
    renderInbox(tree);
    renderTelemetry(tree, resume);
    switchTab(activeTab);

    const subBtn = document.getElementById('inbox-submit');
    if (isStatic && subBtn) {
      subBtn.disabled = true;
      subBtn.textContent = '静态快照只读（运行 tt serve 开启实时批注）';
    }
  }

  function applyFilter(next) {
    if (!VALID_FILTERS.has(next)) return;
    statusFilter = next;
    saveFilter(next);
    render();
  }

  function jumpToNode(nodeId, targetTab) {
    const nodes = payload && payload.tree && payload.tree.nodes;
    const target = nodes && nodes[nodeId];
    if (!target) return;
    if (statusFilter !== 'all' && statusBucket(target.status) !== statusFilter) {
      statusFilter = statusBucket(target.status);
      saveFilter(statusFilter);
    }
    if (searchQ && !matchesSearch(target)) {
      searchQ = '';
      const inp = document.getElementById('search-input');
      if (inp) inp.value = '';
    }
    let anc = target.parent_id;
    while (anc && nodes[anc]) {
      collapsed.delete(anc);
      anc = nodes[anc].parent_id;
    }
    selectedId = nodeId;
    if (targetTab) activeTab = targetTab;
    render();
    requestAnimationFrame(() => {
      const row = document.querySelector(`.node-row[data-select="${CSS.escape(nodeId)}"]`);
      if (row) row.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }

  document.addEventListener('click', async e => {
    if (e.target.closest('a.ext-link')) return;

    const popBtn = e.target.closest('#btn-pop-focus');
    if (popBtn) {
      e.stopPropagation();
      if (isStatic) return;
      await fetch('/api/focus/pop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ note: 'human UI pop' }) });
      await loadData(true);
      return;
    }

    const ribExt = e.target.closest('[data-ribbon-ext]');
    if (ribExt) {
      const key = ribExt.getAttribute('data-ribbon-ext');
      switchTab('telemetry', 'ext-panel-' + safeDomId(key));
      return;
    }

    const ribAct = e.target.closest('[data-ribbon-action]');
    if (ribAct) {
      const act = ribAct.getAttribute('data-ribbon-action');
      if (act === 'handles') {
        switchTab('telemetry', 'sec-handles');
      } else if (act === 'agents') {
        switchTab('agents');
      } else if (act === 'focus') {
        const activeId = payload && payload.tree && payload.tree.active_node_id;
        if (activeId) jumpToNode(activeId, 'detail');
        else switchTab('telemetry', 'sec-stack');
      }
      return;
    }

    const togBind = e.target.closest('[data-agent-toggle-bind]');
    if (togBind) {
      const id = togBind.getAttribute('data-agent-toggle-bind');
      openBindAgentId = openBindAgentId === id ? null : id;
      openDispatchAgentId = null;
      openAdoptAgentId = null;
      renderAgentsPanel();
      return;
    }

    const togDisp = e.target.closest('[data-agent-toggle-dispatch]');
    if (togDisp) {
      const id = togDisp.getAttribute('data-agent-toggle-dispatch');
      openDispatchAgentId = openDispatchAgentId === id ? null : id;
      openBindAgentId = null;
      openAdoptAgentId = null;
      renderAgentsPanel();
      return;
    }

    const togAdopt = e.target.closest('[data-agent-toggle-adopt]');
    if (togAdopt) {
      const id = togAdopt.getAttribute('data-agent-toggle-adopt');
      openAdoptAgentId = openAdoptAgentId === id ? null : id;
      openBindAgentId = null;
      openDispatchAgentId = null;
      renderAgentsPanel();
      return;
    }

    if (e.target.closest('[data-agent-cancel-form]')) {
      openBindAgentId = null;
      openDispatchAgentId = null;
      openAdoptAgentId = null;
      renderAgentsPanel();
      return;
    }

    const copyBtn = e.target.closest('[data-agent-copy-listen]');
    if (copyBtn) {
      const id = copyBtn.getAttribute('data-agent-copy-listen');
      const cmd = `tt agent listen --id ${id} --api-base ${window.location.origin}`;
      try {
        await copyText(cmd);
        const orig = copyBtn.textContent;
        copyBtn.textContent = '已复制 ✓';
        setAgentsMsg(`已复制监听命令：${cmd}`);
        setTimeout(() => { copyBtn.textContent = orig; }, 1600);
      } catch (_) {
        setAgentsMsg('复制失败，请手动运行：' + cmd, true);
      }
      return;
    }

    const delBtn = e.target.closest('[data-agent-delete]');
    if (delBtn && !isStatic) {
      const id = delBtn.getAttribute('data-agent-delete');
      try {
        const r = await fetch(`/api/agents/${encodeURIComponent(id)}/delete`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const d = await r.json();
        if (d.ok) {
          if (openAdoptAgentId === id) openAdoptAgentId = null;
          setAgentsMsg(`已忽略并移除窗口 ${id}`);
          await loadAgentsData(true);
        } else {
          setAgentsMsg('移除失败：' + (d.error || '未知错误'), true);
        }
      } catch (_) {
        setAgentsMsg('网络请求失败，无法移除窗口', true);
      }
      return;
    }

    const openInbox = e.target.closest('[data-open-inbox]');
    if (openInbox) {
      const nid = openInbox.getAttribute('data-open-inbox');
      const inboxNode = document.getElementById('inbox-node');
      if (inboxNode && nid) inboxNode.value = nid;
      switchTab('inbox');
      const ta = document.getElementById('inbox-text');
      if (ta) ta.focus();
      return;
    }

    const chkTog = e.target.closest('[data-toggle-chk]');
    if (chkTog) {
      e.stopPropagation();
      const id = chkTog.getAttribute('data-toggle-chk');
      toggledChecklists.has(id) ? toggledChecklists.delete(id) : toggledChecklists.add(id);
      render(); return;
    }

    const pathTog = e.target.closest('[data-toggle-path]');
    if (pathTog) {
      e.stopPropagation();
      const id = pathTog.getAttribute('data-toggle-path');
      expandedPathSteps.has(id) ? expandedPathSteps.delete(id) : expandedPathSteps.add(id);
      render(); return;
    }

    const tog = e.target.closest('[data-toggle]');
    if (tog) {
      e.stopPropagation();
      const id = tog.getAttribute('data-toggle');
      collapsed.has(id) ? collapsed.delete(id) : collapsed.add(id);
      render(); return;
    }

    const arc = e.target.closest('[data-archive-toggle]');
    if (arc) {
      e.stopPropagation();
      const key = arc.getAttribute('data-archive-toggle');
      expandedDoneGroups.has(key) ? expandedDoneGroups.delete(key) : expandedDoneGroups.add(key);
      render(); return;
    }

    const fltJump = e.target.closest('[data-set-filter]');
    if (fltJump) { applyFilter(fltJump.getAttribute('data-set-filter')); return; }

    if (e.target.closest('[data-clear-search]')) {
      searchQ = '';
      const inp = document.getElementById('search-input');
      if (inp) inp.value = '';
      render(); return;
    }

    const jumpEl = e.target.closest('[data-jump-node]');
    if (jumpEl) {
      jumpToNode(jumpEl.getAttribute('data-jump-node'), 'detail');
      return;
    }

    const sel = e.target.closest('[data-select]');
    if (sel) {
      selectedId = sel.getAttribute('data-select');
      if (activeTab === 'telemetry') activeTab = 'detail';
      render(); return;
    }

    const pbtn = e.target.closest('[data-push]');
    if (pbtn && !isStatic) {
      await fetch('/api/focus/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ node_id: pbtn.getAttribute('data-push'), reason: 'human UI push' }) });
      await loadData(true);
    }
  });
  document.addEventListener('change', async e => {
    if (e.target && e.target.id === 'detail-prio' && !isStatic) {
      await fetch('/api/node/priority', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ node_id: e.target.getAttribute('data-prio-node'), priority: e.target.value }) });
      await loadData(true);
    }
  });

  document.getElementById('inspector-tabs').addEventListener('click', e => {
    const tab = e.target.closest('[data-tab]');
    if (!tab) return;
    switchTab(tab.getAttribute('data-tab'));
  });

  document.getElementById('inspector-tabs').addEventListener('keydown', e => {
    const tabs = Array.from(document.querySelectorAll('#inspector-tabs .seg-tab'));
    const idx = tabs.indexOf(document.activeElement);
    if (idx < 0) return;
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      e.preventDefault();
      const next = tabs[(idx + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
      next.focus();
      switchTab(next.getAttribute('data-tab'));
    }
  });

  document.getElementById('ribbon-focus').addEventListener('keydown', e => {
    if ((e.key === 'Enter' || e.key === ' ') && e.target === e.currentTarget) {
      e.preventDefault();
      const activeId = payload && payload.tree && payload.tree.active_node_id;
      if (activeId) jumpToNode(activeId, 'detail');
      else switchTab('telemetry', 'sec-stack');
    }
  });

  document.getElementById('status-filters').addEventListener('click', e => {
    const b = e.target.closest('[data-st]'); if (!b) return;
    applyFilter(b.getAttribute('data-st'));
  });

  document.getElementById('search-input').addEventListener('input', e => {
    searchQ = (e.target.value || '').trim().toLowerCase();
    render();
  });

  document.addEventListener('keydown', e => {
    const tag = document.activeElement ? document.activeElement.tagName : '';
    if (e.key === '/' && tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') {
      e.preventDefault();
      document.getElementById('search-input').focus();
    }
  });

  document.getElementById('btn-expand-all').addEventListener('click', () => {
    collapsed.clear();
    expandedDoneGroups.add('__ROOT__');
    if (payload && payload.tree && payload.tree.nodes) {
      Object.values(payload.tree.nodes).forEach(n => {
        if (!isTerminal(n)) expandedDoneGroups.add(n.id);
      });
    }
    render();
  });

  document.getElementById('btn-collapse-done').addEventListener('click', () => {
    if (!payload) return;
    expandedDoneGroups.clear();
    Object.values(payload.tree.nodes || {}).forEach(n => { if (isTerminal(n)) collapsed.add(n.id); });
    render();
  });

  document.getElementById('btn-refresh').addEventListener('click', () => { loadData(true); loadAgentsData(true); });
  const btnRefreshAgents = document.getElementById('btn-refresh-agents');
  if (btnRefreshAgents) btnRefreshAgents.addEventListener('click', () => loadAgentsData(true));
  const btnDiscoverAgents = document.getElementById('btn-discover-agents');
  if (btnDiscoverAgents) {
    if (isStatic) btnDiscoverAgents.disabled = true;
    btnDiscoverAgents.addEventListener('click', async () => {
      if (isStatic) return;
      btnDiscoverAgents.disabled = true;
      setAgentsMsg('正在扫描工作空间窗口…');
      try {
        const r = await fetch('/api/agents/discover', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const d = await r.json();
        if (d.skipped) setAgentsMsg('未配置本地发现环境：' + (d.reason || '已跳过'), true);
        else if (d.ok) setAgentsMsg(`扫描完成：发现 ${d.discovered_count || 0} 个窗口（新增 ${(d.created || []).length}）`);
        else setAgentsMsg('扫描失败：' + (d.error || '未知错误'), true);
        await loadAgentsData(true);
      } catch (_) {
        setAgentsMsg('扫描请求失败，请检查服务是否在线', true);
      } finally {
        btnDiscoverAgents.disabled = false;
      }
    });
  }

  const panelAgentsEl = document.getElementById('panel-agents');
  if (panelAgentsEl) {
    panelAgentsEl.addEventListener('submit', async e => {
      const bindForm = e.target.closest('[data-agent-bind-form]');
      if (bindForm) {
        e.preventDefault();
        if (isStatic) return;
        const id = bindForm.getAttribute('data-agent-bind-form');
        const body = {
          managed: true,
          owned_doc_prefixes: splitCsv(bindForm.elements.owned_doc_prefixes.value),
          owned_nodes: splitCsv(bindForm.elements.owned_nodes.value),
          role: String(bindForm.elements.role.value || '').trim(),
          is_default_coordinator: Boolean(bindForm.elements.is_default_coordinator.checked)
        };
        try {
          const r = await fetch(`/api/agents/${encodeURIComponent(id)}/bind`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
          const d = await r.json();
          if (d.ok) {
            openBindAgentId = null;
            openAdoptAgentId = null;
            setAgentsMsg(`已更新 ${id} 纳管与路由绑定`);
            await loadAgentsData(true);
            await refreshInboxRoutePreview();
          } else {
            setAgentsMsg('保存失败：' + (d.error || '未知错误'), true);
          }
        } catch (_) {
          setAgentsMsg('网络请求失败，保存绑定失败', true);
        }
        return;
      }
      const dispForm = e.target.closest('[data-agent-dispatch-form]');
      if (dispForm) {
        e.preventDefault();
        if (isStatic) return;
        const id = dispForm.getAttribute('data-agent-dispatch-form');
        const message = String(dispForm.elements.message.value || '').trim();
        if (!message) return;
        const body = {
          from_agent: 'human-ui',
          to_agent: id,
          kind: String(dispForm.elements.kind.value || 'request'),
          node_id: String(dispForm.elements.node_id.value || '').trim(),
          message
        };
        try {
          const r = await fetch('/api/agent-events', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
          const d = await r.json();
          if (d.ok) {
            openDispatchAgentId = null;
            setAgentsMsg(`已派发协作事件 ${(d.event && d.event.event_id) || ''} → ${id}`);
            await loadAgentsData(true);
          } else {
            setAgentsMsg('派发失败：' + (d.error || '未知错误'), true);
          }
        } catch (_) {
          setAgentsMsg('网络请求失败，派发协作失败', true);
        }
      }
    });
  }

  const inboxNodeInput = document.getElementById('inbox-node');
  if (inboxNodeInput) inboxNodeInput.addEventListener('input', () => refreshInboxRoutePreview(inboxNodeInput.value));
  const inboxTargetSel = document.getElementById('inbox-target-agent');
  if (inboxTargetSel) inboxTargetSel.addEventListener('change', () => syncInboxTargetSelect());
  const btnReloadNow = document.getElementById('btn-reload-now');
  if (btnReloadNow) btnReloadNow.addEventListener('click', () => triggerReload());
  const btnReloadLater = document.getElementById('btn-reload-later');
  if (btnReloadLater) btnReloadLater.addEventListener('click', () => {
    dismissedUiVersion = latestUiVersion;
    const bar = document.getElementById('ui-update-bar');
    if (bar) bar.hidden = true;
  });

  document.getElementById('inbox-form').addEventListener('submit', async e => {
    e.preventDefault();
    if (isStatic) return;
    const textEl = document.getElementById('inbox-text');
    const text = textEl.value.trim();
    if (!text) return;
    const node_id = document.getElementById('inbox-node').value.trim();
    const action = document.getElementById('inbox-action').value;
    const targetSel = document.getElementById('inbox-target-agent');
    const target_agent_id = targetSel ? String(targetSel.value || '').trim() : '';
    const msg = document.getElementById('inbox-msg');
    try {
      const reqBody = { node_id, text, action };
      if (target_agent_id) reqBody.target_agent_id = target_agent_id;
      const r = await fetch('/api/inbox', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(reqBody) });
      const res = await r.json();
      if (res.ok) {
        textEl.value = '';
        if (targetSel) targetSel.value = '';
        syncInboxTargetSelect();
        const dst = res.target_agent_name || res.target_agent_id;
        msg.className = 'form-msg';
        msg.textContent = `已写入 ${res.note_id}${dst ? ' → ' + dst : ''}，Agent 下一轮将自动读取`;
        if (pendingUiReload) {
          triggerReload();
          return;
        }
        await loadData(true);
      } else {
        msg.className = 'form-msg err';
        msg.textContent = '写入失败：' + (res.error || '未知错误');
      }
    } catch (err) {
      msg.className = 'form-msg err';
      msg.textContent = '网络请求失败，请检查服务是否在线';
    }
  });

  syncFilterTabs(null);
  switchTab(activeTab);
  loadData();
  loadAgentsData(true);
  if (!isStatic) {
    setInterval(() => { loadData(); loadAgentsData(false); }, 2000);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') { loadData(false); loadAgentsData(false); }
    });
    window.addEventListener('focus', () => { loadData(false); loadAgentsData(false); });
  }
})();
