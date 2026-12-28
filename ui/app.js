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
  const VALID_FILTERS = new Set(['active', 'queued', 'done', 'all']);
  const FILTER_STORAGE_KEY = 'tasktree.statusFilter.v1';
  const PRIO_ORD = { P0: 0, P1: 1, P2: 2, P3: 3 };
  const ST_ORD = { in_progress: 0, preempted: 1, blocked: 2, pending: 3, paused: 4, done: 5, cancelled: 6 };
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
  function fmtLocalTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    const pad = n => String(n).padStart(2, '0');
    const bj = new Date(d.getTime() + 8 * 3600 * 1000);
    return `${bj.getUTCFullYear()}-${pad(bj.getUTCMonth() + 1)}-${pad(bj.getUTCDate())} ${pad(bj.getUTCHours())}:${pad(bj.getUTCMinutes())}:${pad(bj.getUTCSeconds())} 北京时间`;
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
  let selectedId = null;
  let statusFilter = loadSavedFilter();
  let searchQ = '';
  const collapsed = new Set();
  const expandedDoneGroups = new Set();

  function statusBucket(st) {
    if (ACTIVE_STATUSES.has(st)) return 'active';
    if (QUEUED_STATUSES.has(st)) return 'queued';
    if (DONE_STATUSES.has(st)) return 'done';
    return 'queued';
  }
  function isTerminal(n) { return Boolean(n && DONE_STATUSES.has(n.status)); }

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
    mp.textContent = isStatic ? 'STATIC SNAPSHOT' : 'LIVE · 2s REFRESH';
    mp.className = 'mode-pill' + (isStatic ? ' static' : '');
    const tsEl = document.getElementById('updated-ts');
    tsEl.textContent = '更新: ' + fmtLocalTime(tree.updated_at || '');
    tsEl.title = 'UTC: ' + (tree.updated_at || '');
    const c = resume.counts || {};
    const tot = Object.keys(tree.nodes || {}).length;
    document.getElementById('top-stats').innerHTML =
      `<span class="stat-chip">总计 <strong>${tot}</strong></span>` +
      `<span class="stat-chip">进行中 <strong>${c.in_progress || 0}</strong></span>` +
      `<span class="stat-chip">插队挂起 <strong>${c.preempted || 0}</strong></span>` +
      `<span class="stat-chip">阻塞 <strong>${c.blocked || 0}</strong></span>` +
      `<span class="stat-chip">已完成 <strong>${c.done || 0}</strong></span>`;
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
        ? `<button type="button" class="twisty" data-toggle="${esc(n.id)}" aria-expanded="${isCol ? 'false' : 'true'}">${isCol ? '▸' : '▾'}</button>`
        : '<span class="twisty">·</span>';
      const prog = allKids.length
        ? `<span class="prog-mini"><span class="prog-track"><span class="prog-fill" style="width:${rp.pct}%"></span></span>${rp.done}/${rp.total}</span>`
        : '';
      const handles = (n.async_handles || []).filter(h => h.status === 'running' || h.status === 'waiting')
        .map(h => {
          const tags = [];
          if (h.pid != null) tags.push(`PID ${h.pid}`);
          if (h.lease_minutes != null) tags.push(`TTL ${h.lease_minutes}m`);
          if (h.heartbeat_file) tags.push('HB');
          const badge = tags.length ? ` [${tags.join('·')}]` : '';
          return `<span class="handle-chip">${esc(h.kind)}:${esc(h.label)}${esc(badge)}</span>`;
        }).join('');
      const ctxTag = !directMatch ? '<span class="ctx-tag">路径</span>' : '';
      return `<li class="tree-item"><div class="${cls.join(' ')}" data-select="${esc(n.id)}">` +
        `${twisty}<span class="pill prio-${esc(n.priority)}">${esc(n.priority)}</span>` +
        `<span class="node-id">${esc(n.id)}</span>` +
        `<span class="node-title">${esc(n.title)}</span>` +
        `${ctxTag}${handles}${prog}` +
        `<span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span>` +
        `<span class="owner-tag">${esc(n.owner)}</span></div>` +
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
          `<span class="archive-chev">${isOpen ? '▾' : '▸'}</span>` +
          `<span class="archive-lbl">已完成归档</span>` +
          `<span class="archive-cnt">${doneKids.length}</span>` +
          `${subHint}` +
          `<span class="archive-hint">${isOpen ? '点击收起' : '点击展开'}</span>` +
          `</button>` +
          (isOpen ? `<ul class="tree-branch done-archive-list">${doneKids.map(renderNodeItem).join('')}</ul>` : '') +
          `</li>`;
      }
      html += '</ul>';
      return html;
    }

    const treeHtml = buildBranch(null, false);
    if (treeHtml) {
      rootEl.innerHTML = treeHtml;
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

  function renderSideRail(tree, resume) {
    const nodes = tree.nodes || {};
    const stackEl = document.getElementById('stack-list');
    const frames = [];
    if (resume.active) frames.push({ top: true, id: resume.active.id, title: resume.active.title, status: 'in_progress', priority: resume.active.priority, reason: '当前焦点', checkpoint: (resume.active.checkpoint || {}).summary || '', next_action: (resume.active.checkpoint || {}).next_action || '' });
    (resume.suspended_stack || []).forEach(s => frames.push(Object.assign({ top: false }, s)));
    stackEl.innerHTML = frames.length ? frames.map((f, i) =>
      `<div class="stack-frame ${f.top ? 'top' : 'suspended'}" data-select="${esc(f.id)}">` +
      `<div><strong>${f.top ? '▶ TOP' : '⏸ #' + i}</strong> <span class="pill prio-${esc(f.priority)}">${esc(f.priority)}</span> ` +
      `<span class="node-id">${esc(f.id)}</span> ${esc(f.title)}</div>` +
      (f.reason ? `<div class="stack-meta">原因: ${esc(f.reason)}</div>` : '') +
      (f.checkpoint ? `<div class="stack-meta">现场快照: ${esc(f.checkpoint)}</div>` : '') +
      (f.next_action ? `<div class="stack-meta">恢复下一步: ${esc(f.next_action)}</div>` : '') +
      `</div>`
    ).join('') : '<div class="empty-hint">当前焦点栈为空</div>';

    const handles = resume.running_handles || [];
    document.getElementById('handles-cnt').textContent = String(handles.length);
    document.getElementById('handles-list').innerHTML = handles.length ? handles.map(h => {
      const badges = [];
      if (h.pid != null) badges.push(`<span class="owner-tag">PID ${esc(h.pid)}</span>`);
      if (h.lease_minutes != null) badges.push(`<span class="owner-tag">TTL ${esc(h.lease_minutes)}m</span>`);
      if (h.heartbeat_file) badges.push(`<span class="owner-tag" title="${esc(h.heartbeat_file)}">HB</span>`);
      const badgeHtml = badges.length ? ' ' + badges.join(' ') : '';
      return `<div class="handle-item" data-select="${esc(h.node_id)}" style="cursor:pointer">` +
        `<div><span class="handle-chip">${esc(h.kind)} · ${esc(h.status)}</span>${badgeHtml} <strong>${esc(h.label)}</strong></div>` +
        `<div class="stack-meta">归属节点: ${esc(h.node_id)} (${esc(h.node_title)}) ${h.ref ? '· ' + esc(h.ref) : ''}</div></div>`;
    }).join('') : '<div class="empty-hint">暂无运行中的外部异步句柄</div>';

    const extWrap = document.getElementById('ext-panels');
    if (extWrap) {
      const exts = tree.extensions || {};
      const keys = Object.keys(exts);
      extWrap.innerHTML = keys.map(k => {
        const panel = exts[k] || {};
        const title = panel.title || k;
        const badge = panel.badge || '';
        const statusCls = panel.status === 'alert' ? 'overdue' : (panel.status === 'ok' ? 'ok' : '');
        const banner = panel.banner ? `<div class="audit-banner ${statusCls}">${esc(panel.banner)}</div>` : '';
        const items = Array.isArray(panel.items) ? '<div class="res-grid">' + panel.items.map(it => {
          const rowCls = it.tone ? 'res-' + esc(it.tone) : '';
          return `<div class="res-row ${rowCls}"><div><strong>${esc(it.label || '')}</strong>${it.tag ? ` <span class="owner-tag">${esc(it.tag)}</span>` : ''}${it.detail ? `<span class="stack-meta"> · ${esc(it.detail)}</span>` : ''}</div></div>`;
        }).join('') + '</div>' : '';
        return `<section class="card" style="margin-bottom:14px"><div class="card-head"><h3>${esc(title)}</h3>${badge ? `<span class="badge-cnt">${esc(badge)}</span>` : ''}</div><div class="card-body">${banner}${items}</div></section>`;
      }).join('');
    }

    const notes = (tree.human_inbox || []).slice().reverse();
    const unreadCnt = notes.filter(n => !n.acked).length;
    document.getElementById('inbox-cnt').textContent = `${unreadCnt} 未读 / ${notes.length}`;
    document.getElementById('inbox-list').innerHTML = notes.length ? notes.slice(0, 10).map(n =>
      `<div class="note-item ${n.acked ? '' : 'unread'}">` +
      `<div><strong>${esc(n.note_id)}</strong> [${esc(n.action)}] → <code>${esc(n.node_id || 'ROOT')}</code> ` +
      `<span class="pill ${n.acked ? 'st-done' : 'st-in_progress'}">${n.acked ? '已消费' : '待 Agent 读取'}</span></div>` +
      `<div style="margin-top:3px">${esc(n.text)}</div>` +
      `<div class="stack-meta" title="UTC: ${esc(n.created_at)}">${esc(n.author)} · ${esc(fmtLocalTime(n.created_at))}</div></div>`
    ).join('') : '<div class="empty-hint">暂无人类异步批注</div>';

    if (!selectedId || !nodes[selectedId]) {
      const firstActive = Object.values(nodes).find(n => ACTIVE_STATUSES.has(n.status));
      selectedId = tree.active_node_id || (firstActive && firstActive.id) || Object.keys(nodes)[0] || null;
    }
    renderDetail(nodes, selectedId, tree.active_node_id);
  }

  function renderDetail(nodes, id, activeId) {
    const el = document.getElementById('detail-body');
    const n = id && nodes[id];
    if (!n) { el.innerHTML = '<div class="empty-hint">点击左侧任意任务节点查看详情</div>'; return; }
    document.getElementById('detail-title').textContent = `节点详情 · ${n.id}`;
    const inboxNode = document.getElementById('inbox-node');
    if (inboxNode && !inboxNode.matches(':focus')) inboxNode.value = n.id;

    const actionsHtml = !isStatic ? (
      `<div class="detail-actions">` +
      (n.id !== activeId && n.status !== 'done' && n.status !== 'cancelled'
        ? `<button type="button" class="mini-btn" data-push="${esc(n.id)}">▶ 切为当前焦点 (Push)</button>` : '') +
      `<select id="detail-prio" class="mini-btn" data-prio-node="${esc(n.id)}">` +
      ['P0', 'P1', 'P2', 'P3'].map(p => `<option value="${p}"${p === n.priority ? ' selected' : ''}>优先级 ${p}</option>`).join('') +
      `</select></div>`
    ) : '';

    const cp = n.checkpoint ? `<div class="kv-row"><div class="kv-lbl">现场快照 (Checkpoint)</div><div class="cp-box">` +
      `<div><strong>进度:</strong> ${esc(n.checkpoint.summary || '—')}</div>` +
      (n.checkpoint.next_action ? `<div><strong>恢复下一步:</strong> ${esc(n.checkpoint.next_action)}</div>` : '') +
      `</div></div>` : '';
    const ac = (n.acceptance_criteria || []).length ? `<div class="kv-row"><div class="kv-lbl">验收门禁 (Completion Criteria)</div><ul>` +
      n.acceptance_criteria.map(c => `<li>${esc(c)}</li>`).join('') + `</ul></div>` : '';
    const cl = (n.checklist || []).length ? `<div class="kv-row"><div class="kv-lbl">结构化检查项 (Checklist Gate)</div><div class="res-grid">` +
      n.checklist.map(c => `<div class="res-row"><div><code>${esc(c.key)}</code> <strong>${esc(c.label)}</strong> <span class="pill st-${c.status === 'pass' || c.status === 'fixed' ? 'done' : (c.status === 'fail' ? 'blocked' : 'pending')}">${esc(c.status)}</span>${c.note ? `<span class="stack-meta"> · ${esc(c.note)}</span>` : ''}</div></div>`).join('') + `</div></div>` : '';
    const ev = (n.evidence || []).length ? `<div class="kv-row"><div class="kv-lbl">已附证据 (Evidence)</div>` +
      n.evidence.map(e => `<div class="ev-item">${esc(e.note)} ${e.ref ? `<code>${esc(e.ref)}</code>` : ''}</div>`).join('') + `</div>` : '';

    el.innerHTML = `${actionsHtml}` +
      `<div class="kv-row"><div class="kv-lbl">标题</div><div><strong>${esc(n.title)}</strong> ` +
      `<span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span></div></div>` +
      (n.summary ? `<div class="kv-row"><div class="kv-lbl">说明</div><div>${esc(n.summary)}</div></div>` : '') +
      (n.blocked_reason ? `<div class="kv-row"><div class="kv-lbl">阻塞原因</div><div style="color:var(--err)">${esc(n.blocked_reason)}</div></div>` : '') +
      ((n.depends_on || []).length ? `<div class="kv-row"><div class="kv-lbl">前置依赖</div><div>${n.depends_on.map(d => `<code>${esc(d)}</code>`).join(', ')}</div></div>` : '') +
      cp + cl + ac + ev;
  }

  function render() {
    if (!payload || !payload.tree) return;
    const cnts = syncFilterTabs(payload.tree.nodes || {});
    renderTopbar(payload.tree, payload.resume || {});
    renderTree(payload.tree, payload.rollups || {}, cnts);
    renderSideRail(payload.tree, payload.resume || {});
    const btnPop = document.getElementById('btn-pop-focus');
    const subBtn = document.getElementById('inbox-submit');
    if (isStatic) {
      if (btnPop) btnPop.style.display = 'none';
      if (subBtn) { subBtn.disabled = true; subBtn.textContent = '静态快照只读（运行 tt serve 开启实时批注）'; }
    }
  }

  function applyFilter(next) {
    if (!VALID_FILTERS.has(next)) return;
    statusFilter = next;
    saveFilter(next);
    render();
  }

  document.addEventListener('click', async e => {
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
    const sel = e.target.closest('[data-select]');
    if (sel) { selectedId = sel.getAttribute('data-select'); render(); return; }
    const pbtn = e.target.closest('[data-push]');
    if (pbtn && !isStatic) {
      await fetch('/api/focus/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ node_id: pbtn.getAttribute('data-push'), reason: 'human UI push' }) });
      await loadData(true);
    }
  });

  document.addEventListener('change', async e => {
    if (e.target && e.target.id === 'detail-prio' && !isStatic) {
      await fetch('/api/node/priority', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ node_id: e.target.getAttribute('data-prio-node'), priority: e.target.value }) });
      await loadData();
    }
  });

  document.getElementById('status-filters').addEventListener('click', e => {
    const b = e.target.closest('[data-st]'); if (!b) return;
    applyFilter(b.getAttribute('data-st'));
  });
  document.getElementById('search-input').addEventListener('input', e => { searchQ = (e.target.value || '').trim().toLowerCase(); render(); });
  document.addEventListener('keydown', e => { if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') { e.preventDefault(); document.getElementById('search-input').focus(); } });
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
  document.getElementById('btn-refresh').addEventListener('click', () => loadData(true));
  document.getElementById('btn-pop-focus').addEventListener('click', async () => {
    if (isStatic) return;
    await fetch('/api/focus/pop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ note: 'human UI pop' }) });
    await loadData(true);
  });
  document.getElementById('inbox-form').addEventListener('submit', async e => {
    e.preventDefault();
    if (isStatic) return;
    const text = document.getElementById('inbox-text').value.trim();
    if (!text) return;
    const node_id = document.getElementById('inbox-node').value.trim();
    const action = document.getElementById('inbox-action').value;
    const r = await fetch('/api/inbox', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ node_id, text, action }) });
    const res = await r.json();
    const msg = document.getElementById('inbox-msg');
    if (res.ok) {
      document.getElementById('inbox-text').value = '';
      msg.textContent = `已写入 ${res.note_id}，Agent 下一轮将自动读取`;
      await loadData();
    } else { msg.textContent = '失败: ' + (res.error || ''); }
  });

  syncFilterTabs(null);
  loadData();
  if (!isStatic) setInterval(loadData, 2000);
})();
