/* SPDX-License-Identifier: Apache-2.0 */
(function () {
  const ST_ZH = {
    in_progress: '进行中', preempted: '插队挂起', blocked: '阻塞',
    pending: '待做', paused: '暂停', done: '已完成', cancelled: '已取消'
  };
  const PRIO_ORD = { P0: 0, P1: 1, P2: 2, P3: 3 };
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
  function fmtLocalTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    const pad = n => String(n).padStart(2, '0');
    const bj = new Date(d.getTime() + 8 * 3600 * 1000);
    return `${bj.getUTCFullYear()}-${pad(bj.getUTCMonth() + 1)}-${pad(bj.getUTCDate())} ${pad(bj.getUTCHours())}:${pad(bj.getUTCMinutes())}:${pad(bj.getUTCSeconds())} 北京时间`;
  }

  let payload = null;
  let lastRenderedSig = '';
  let selectedId = null;
  let statusFilter = 'all';
  let searchQ = '';
  const collapsed = new Set();
  const isStatic = Boolean(window.__TASKTREE_SNAPSHOT__);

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
      .sort((a, b) => (PRIO_ORD[a.priority] ?? 9) - (PRIO_ORD[b.priority] ?? 9) || a.id.localeCompare(b.id));
  }

  function matchesNode(n) {
    const stOk = statusFilter === 'all' || n.status === statusFilter;
    if (!stOk) return false;
    if (!searchQ) return true;
    const hay = [n.id, n.title, n.summary, (n.tags || []).join(' '), n.checkpoint ? n.checkpoint.summary : ''].join(' ').toLowerCase();
    return hay.includes(searchQ);
  }

  function hasVisibleInSubtree(nodes, id) {
    const n = nodes[id];
    if (!n) return false;
    if (matchesNode(n)) return true;
    return childrenOf(nodes, id).some(c => hasVisibleInSubtree(nodes, c.id));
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

  function renderTree(tree, rollups) {
    const nodes = tree.nodes || {};
    const rootEl = document.getElementById('tree-root');
    let visibleCount = 0;

    function buildBranch(pid) {
      const kids = childrenOf(nodes, pid).filter(c => hasVisibleInSubtree(nodes, c.id));
      if (!kids.length) return '';
      return '<ul class="tree-branch">' + kids.map(n => {
        visibleCount++;
        const allKids = childrenOf(nodes, n.id);
        const isCol = collapsed.has(n.id);
        const rp = rollups[n.id] || { done: 0, total: 1, pct: 0 };
        const cls = ['node-row', 'st-' + n.status];
        if (n.id === selectedId) cls.push('selected');
        if (n.id === tree.active_node_id) cls.push('is-active');
        else if (n.status === 'preempted') cls.push('is-preempted');
        const twisty = allKids.length
          ? `<button type="button" class="twisty" data-toggle="${esc(n.id)}">${isCol ? '▸' : '▾'}</button>`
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
        return `<li class="tree-item"><div class="${cls.join(' ')}" data-select="${esc(n.id)}">` +
          `${twisty}<span class="pill prio-${esc(n.priority)}">${esc(n.priority)}</span>` +
          `<span class="node-id">${esc(n.id)}</span>` +
          `<span class="node-title">${esc(n.title)}</span>` +
          `${handles}${prog}` +
          `<span class="pill st-${esc(n.status)}">${esc(ST_ZH[n.status] || n.status)}</span>` +
          `<span class="owner-tag">${esc(n.owner)}</span></div>` +
          (!isCol ? buildBranch(n.id) : '') + '</li>';
      }).join('') + '</ul>';
    }

    rootEl.innerHTML = buildBranch(null) || '<div class="empty-hint">无匹配的任务节点</div>';
    document.getElementById('tree-count').textContent = `显示 ${visibleCount} 个节点`;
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

    if (!selectedId || !nodes[selectedId]) selectedId = tree.active_node_id || Object.keys(nodes)[0] || null;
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
    renderTopbar(payload.tree, payload.resume || {});
    renderTree(payload.tree, payload.rollups || {});
    renderSideRail(payload.tree, payload.resume || {});
    const btnPop = document.getElementById('btn-pop-focus');
    const subBtn = document.getElementById('inbox-submit');
    if (isStatic) {
      if (btnPop) btnPop.style.display = 'none';
      if (subBtn) { subBtn.disabled = true; subBtn.textContent = '静态快照只读（运行 tt serve 开启实时批注）'; }
    }
  }

  document.addEventListener('click', async e => {
    const tog = e.target.closest('[data-toggle]');
    if (tog) {
      e.stopPropagation();
      const id = tog.getAttribute('data-toggle');
      collapsed.has(id) ? collapsed.delete(id) : collapsed.add(id);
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
    statusFilter = b.getAttribute('data-st');
    document.querySelectorAll('.flt-btn').forEach(x => x.classList.toggle('active', x === b));
    render();
  });
  document.getElementById('search-input').addEventListener('input', e => { searchQ = (e.target.value || '').trim().toLowerCase(); render(); });
  document.addEventListener('keydown', e => { if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') { e.preventDefault(); document.getElementById('search-input').focus(); } });
  document.getElementById('btn-expand-all').addEventListener('click', () => { collapsed.clear(); render(); });
  document.getElementById('btn-collapse-done').addEventListener('click', () => {
    if (!payload) return;
    Object.values(payload.tree.nodes || {}).forEach(n => { if (n.status === 'done') collapsed.add(n.id); });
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

  loadData();
  if (!isStatic) setInterval(loadData, 2000);
})();
