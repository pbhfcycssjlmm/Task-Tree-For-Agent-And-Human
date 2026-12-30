/* SPDX-License-Identifier: Apache-2.0 */
/* Task-Tree Non-Destructive Document Annotator Overlay (Vanilla JS, zero deps) */
(function () {
  "use strict";
  if (window.__TT_ANNOTATOR_INIT__) return;
  window.__TT_ANNOTATOR_INIT__ = true;

  const cfgEl = document.getElementById("tt-annotator-config");
  if (!cfgEl) return;
  let CFG = {};
  try {
    CFG = JSON.parse(cfgEl.textContent || "{}");
  } catch (_) {
    return;
  }

  const PAGE_PATH = String(CFG.page_path || "");
  if (!PAGE_PATH) return;
  const API_BASE = String(CFG.api_base || "").replace(/\/+$/, "");
  const DEFAULT_NODE = String(CFG.default_target_node || "");
  const DEFAULT_CONV = String(CFG.default_target_conv || "");
  const POLL_MS = Math.max(500, Number(CFG.poll_interval_ms) || 1500);
  const RELOAD_KEY = "tt_ann_reload::" + PAGE_PATH;

  const SKIP_TAGS = new Set([
    "SCRIPT", "STYLE", "NOSCRIPT", "TEXTAREA", "INPUT",
    "SELECT", "OPTION", "TEMPLATE", "CANVAS", "SVG", "MATH"
  ]);

  const STATUS_LABELS = {
    pending: "待接管",
    claimed: "编辑中",
    applied: "已修改",
    resolved: "已验收"
  };

  const ICONS = {
    pen: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>',
    close: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
    plus: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14"/><path d="M5 12h14"/></svg>',
    target: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="2.5"/></svg>',
    check: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
    spark: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-9-9"/><path d="M21 3v6h-6"/></svg>'
  };

  const state = {
    annotations: [],
    version: null,
    lastSha: "",
    lastAnnHash: "",
    filter: "all",
    drawerOpen: false,
    pageComposerOpen: false,
    activeSelection: null,
    popoverMode: "hidden", // hidden | button | form
    focusedAnnId: "",
    submitting: false,
    pollTimer: null,
    clockTimer: null,
    docRoute: null,
    managedAgents: [],
    selTargetAgentId: "",
    pageTargetAgentId: ""
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatElapsed(isoStr) {
    if (!isoStr) return "0s";
    const ms = Date.now() - Date.parse(isoStr);
    if (!Number.isFinite(ms) || ms < 0) return "0s";
    const sec = Math.floor(ms / 1000);
    if (sec < 60) return sec + "s";
    const min = Math.floor(sec / 60);
    const rem = sec % 60;
    if (min < 60) return min + "m" + (rem < 10 ? "0" : "") + rem + "s";
    return Math.floor(min / 60) + "h" + (min % 60) + "m";
  }

  function formatShortTime(isoStr) {
    if (!isoStr) return "";
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return "";
    const p = (n) => (n < 10 ? "0" + n : String(n));
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  async function apiFetch(path, opts) {
    const res = await fetch(API_BASE + path, Object.assign({ cache: "no-store" }, opts || {}));
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || ("HTTP " + res.status));
    }
    return data;
  }

  async function refreshAgentRouting() {
    try {
      const q = new URLSearchParams({ page_path: PAGE_PATH });
      const results = await Promise.all([
        apiFetch("/api/agents/route?" + q.toString()).catch(function () { return null; }),
        apiFetch("/api/agents?managed_only=1").catch(function () { return null; })
      ]);
      const rt = results[0];
      const ag = results[1];
      state.docRoute = rt && (rt.doc_route || rt.route) ? (rt.doc_route || rt.route) : null;
      state.managedAgents = ag && Array.isArray(ag.agents)
        ? ag.agents.filter(function (a) { return a && a.managed; })
        : [];
      syncOpenRouteBars();
    } catch (_) {
      // Degrade gracefully when agent registry is unavailable
    }
  }

  function renderTargetRouteBar(selectId, selectedVal) {
    if (!state.managedAgents.length) return "";
    const autoId = (state.docRoute && state.docRoute.agent_id) || "";
    const autoName = (state.docRoute && (state.docRoute.display_name || state.docRoute.agent_id)) || "未匹配默认";
    const picked = selectedVal
      ? state.managedAgents.find(function (a) { return a.agent_id === selectedVal; })
      : null;
    const effName = picked ? (picked.display_name || picked.agent_id) : autoName;
    const others = state.managedAgents.filter(function (a) { return a.agent_id !== autoId; });
    const opts = '<option value="">自动路由（' + esc(autoName) + '）</option>' +
      others.map(function (a) {
        const sel = a.agent_id === selectedVal ? " selected" : "";
        return '<option value="' + esc(a.agent_id) + '"' + sel + '>' + esc(a.display_name || a.agent_id) + '</option>';
      }).join("");
    return (
      '<div class="tt-ann-route-bar" data-tt-route-bar="' + esc(selectId) + '">' +
      '<span class="tt-ann-route-text">将直达：<strong class="tt-ann-route-name">' + esc(effName) + '</strong></span>' +
      '<select class="tt-ann-target-select" id="' + esc(selectId) + '" aria-label="改派目标 Agent">' +
      opts + '</select></div>'
    );
  }

  function syncOpenRouteBars() {
    [["tt-ann-sel-target", "selTargetAgentId", "tt-ann-sel-route-slot"],
     ["tt-ann-page-target", "pageTargetAgentId", "tt-ann-page-route-slot"]].forEach(function (item) {
      const slot = document.getElementById(item[2]);
      if (!slot) return;
      const curEl = document.getElementById(item[0]);
      if (curEl) state[item[1]] = curEl.value || "";
      slot.innerHTML = renderTargetRouteBar(item[0], state[item[1]]);
    });
  }

  function findNearestHeading(node) {
    let el = node && node.nodeType === 1 ? node : (node && node.parentElement);
    while (el && el !== document.body && el !== document.documentElement) {
      if (el.matches && el.matches("h1,h2,h3,h4,h5,[data-slide-title]")) {
        const t = (el.getAttribute("data-slide-title") || el.textContent || "").trim();
        if (t) return (el.id ? "#" + el.id + " · " : "") + t.slice(0, 80);
      }
      let prev = el.previousElementSibling;
      while (prev) {
        if (prev.matches && prev.matches("h1,h2,h3,h4,h5")) {
          const t = (prev.textContent || "").trim();
          if (t) return (prev.id ? "#" + prev.id + " · " : "") + t.slice(0, 80);
        }
        const inner = prev.querySelectorAll ? prev.querySelectorAll("h1,h2,h3,h4") : [];
        if (inner.length) {
          const last = inner[inner.length - 1];
          const t = (last.textContent || "").trim();
          if (t) return (last.id ? "#" + last.id + " · " : "") + t.slice(0, 80);
        }
        prev = prev.previousElementSibling;
      }
      if (el.matches && el.matches("section,article,[data-slide],.slide")) {
        const h = el.querySelector("h1,h2,h3,h4,.slide-title");
        if (h && h.textContent.trim()) {
          const id = el.id || h.id;
          return (id ? "#" + id + " · " : "") + h.textContent.trim().slice(0, 80);
        }
        if (el.id) return "#" + el.id;
      }
      el = el.parentElement;
    }
    const visibleH = findVisibleHeading();
    return visibleH || (document.title ? document.title.slice(0, 80) : PAGE_PATH);
  }

  function findVisibleHeading() {
    const hs = document.querySelectorAll("h1,h2,h3,section[id] h2,.slide-title");
    let best = "";
    for (let i = 0; i < hs.length; i++) {
      const h = hs[i];
      if (h.closest && h.closest("#tt-ann-root")) continue;
      const r = h.getBoundingClientRect();
      if (r.height === 0 && r.width === 0) continue;
      if (r.top <= 180) {
        best = (h.id ? "#" + h.id + " · " : "") + (h.textContent || "").trim().slice(0, 80);
      } else if (!best && r.top < window.innerHeight) {
        best = (h.id ? "#" + h.id + " · " : "") + (h.textContent || "").trim().slice(0, 80);
        break;
      }
    }
    return best;
  }

  function extractContextFromRange(range) {
    let container = range.commonAncestorContainer;
    if (container.nodeType !== 1) container = container.parentElement;
    while (container && container !== document.body && (container.textContent || "").length < 180) {
      if (container.matches && container.matches("section,article,main,p,li,blockquote,td,div")) break;
      container = container.parentElement;
    }
    if (!container || container === document.documentElement) container = document.body;
    try {
      const beforeRange = document.createRange();
      beforeRange.selectNodeContents(container);
      beforeRange.setEnd(range.startContainer, range.startOffset);
      const beforeTxt = beforeRange.toString().replace(/\s+/g, " ");

      const afterRange = document.createRange();
      afterRange.selectNodeContents(container);
      afterRange.setStart(range.endContainer, range.endOffset);
      const afterTxt = afterRange.toString().replace(/\s+/g, " ");

      return {
        before: beforeTxt.slice(-120),
        after: afterTxt.slice(0, 120)
      };
    } catch (_) {
      return { before: "", after: "" };
    }
  }

  function collectEligibleTextNodes() {
    const nodes = [];
    const rootEl = document.getElementById("tt-ann-root");
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        let p = node.parentElement;
        while (p) {
          if (p === rootEl || p.id === "tt-portal-root" || SKIP_TAGS.has(p.tagName)) return NodeFilter.FILTER_REJECT;
          if (p.classList && p.classList.contains("tt-ann-mark")) return NodeFilter.FILTER_REJECT;
          p = p.parentElement;
        }
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    let n;
    while ((n = walker.nextNode())) nodes.push(n);
    return nodes;
  }

  function clearMarks() {
    const marks = document.querySelectorAll("mark.tt-ann-mark");
    marks.forEach(function (m) {
      const parent = m.parentNode;
      if (!parent) return;
      while (m.firstChild) parent.insertBefore(m.firstChild, m);
      parent.removeChild(m);
      parent.normalize();
    });
  }

  function findMatchRangeInFlat(flat, needle, ctxBefore, ctxAfter) {
    if (!needle) return null;
    const positions = [];
    let idx = flat.indexOf(needle, 0);
    while (idx !== -1) {
      positions.push(idx);
      idx = flat.indexOf(needle, idx + 1);
      if (positions.length > 40) break;
    }
    if (!positions.length) return null;
    if (positions.length === 1 || (!ctxBefore && !ctxAfter)) {
      return { start: positions[0], end: positions[0] + needle.length };
    }
    const bNorm = ctxBefore.replace(/\s+/g, " ").trim().slice(-40);
    const aNorm = ctxAfter.replace(/\s+/g, " ").trim().slice(0, 40);
    let bestPos = positions[0];
    let bestScore = -1;
    for (let i = 0; i < positions.length; i++) {
      const p = positions[i];
      let score = 0;
      if (bNorm) {
        const beforeSlice = flat.slice(Math.max(0, p - bNorm.length - 12), p).replace(/\s+/g, " ");
        if (beforeSlice.includes(bNorm.slice(-20))) score += 2;
      }
      if (aNorm) {
        const afterSlice = flat.slice(p + needle.length, p + needle.length + aNorm.length + 12).replace(/\s+/g, " ");
        if (afterSlice.includes(aNorm.slice(0, 20))) score += 2;
      }
      if (score > bestScore) {
        bestScore = score;
        bestPos = p;
      }
    }
    return { start: bestPos, end: bestPos + needle.length };
  }

  function applyMarks() {
    clearMarks();
    const active = state.annotations.filter(function (a) {
      return a.status !== "resolved" && a.selected_text && a.selected_text.length >= 2;
    });
    if (!active.length) return;

    active.forEach(function (ann) {
      const textNodes = collectEligibleTextNodes();
      if (!textNodes.length) return;
      const segments = [];
      let flat = "";
      for (let i = 0; i < textNodes.length; i++) {
        const txt = textNodes[i].nodeValue;
        const start = flat.length;
        flat += txt;
        segments.push({ node: textNodes[i], start: start, end: flat.length });
      }
      const match = findMatchRangeInFlat(
        flat,
        ann.selected_text,
        ann.context_before || "",
        ann.context_after || ""
      );
      if (!match) return;

      const slices = [];
      for (let i = 0; i < segments.length; i++) {
        const seg = segments[i];
        if (seg.end <= match.start || seg.start >= match.end) continue;
        const localStart = Math.max(0, match.start - seg.start);
        const localEnd = Math.min(seg.node.nodeValue.length, match.end - seg.start);
        if (localEnd > localStart) {
          slices.push({ node: seg.node, start: localStart, end: localEnd });
        }
      }
      // Wrap slices in reverse so earlier offsets remain intact
      for (let i = slices.length - 1; i >= 0; i--) {
        const sl = slices[i];
        try {
          let target = sl.node;
          if (sl.end < target.nodeValue.length) target.splitText(sl.end);
          if (sl.start > 0) target = target.splitText(sl.start);
          const mark = document.createElement("mark");
          mark.className = "tt-ann-mark tt-ann-mark--" + (ann.status || "pending");
          mark.dataset.ttAnnId = ann.annotation_id;
          mark.title = "[" + ann.annotation_id + " · " + (STATUS_LABELS[ann.status] || ann.status) + "] " + ann.comment;
          target.parentNode.insertBefore(mark, target);
          mark.appendChild(target);
        } catch (_) {
          // Never disrupt host DOM
        }
      }
    });
  }

  let rootEl, pillEl, popoverEl, drawerEl, toastEl;

  function mountShell() {
    rootEl = document.createElement("div");
    rootEl.id = "tt-ann-root";
    rootEl.setAttribute("data-tt-annotator", "1");

    pillEl = document.createElement("button");
    pillEl.type = "button";
    pillEl.className = "tt-ann-pill tt-ann-pill--idle";
    pillEl.setAttribute("aria-label", "打开页面批注面板");

    popoverEl = document.createElement("div");
    popoverEl.className = "tt-ann-popover";

    drawerEl = document.createElement("aside");
    drawerEl.className = "tt-ann-drawer";
    drawerEl.setAttribute("aria-label", "页面批注抽屉");

    toastEl = document.createElement("div");
    toastEl.className = "tt-ann-toast";

    rootEl.appendChild(pillEl);
    rootEl.appendChild(popoverEl);
    rootEl.appendChild(drawerEl);
    rootEl.appendChild(toastEl);
    document.body.appendChild(rootEl);
  }

  function computeCounts() {
    const c = { pending: 0, claimed: 0, applied: 0, resolved: 0, total: state.annotations.length };
    state.annotations.forEach(function (a) {
      if (Object.prototype.hasOwnProperty.call(c, a.status)) c[a.status] += 1;
    });
    return c;
  }

  function renderPill() {
    if (!pillEl) return;
    const c = computeCounts();
    const claims = state.annotations.filter(function (a) { return a.status === "claimed"; });
    let cls = "tt-ann-pill tt-ann-pill--idle";
    let label = "批注";
    let meta = "";
    let extraCount = "";

    if (c.claimed > 0) {
      cls = "tt-ann-pill tt-ann-pill--claimed";
      const first = claims[0];
      const who = first.claimed_by || "agent";
      const elapsed = formatElapsed(first.claimed_at || first.updated_at);
      label = "Agent 已接管编辑中";
      meta = who + " · " + elapsed;
      if (c.claimed + c.pending > 1) extraCount = String(c.claimed + c.pending);
    } else if (c.pending > 0) {
      cls = "tt-ann-pill tt-ann-pill--pending";
      label = "待接管 (" + c.pending + ")";
      if (c.applied > 0) meta = "已改 " + c.applied;
    } else if (c.applied > 0) {
      cls = "tt-ann-pill tt-ann-pill--applied";
      label = "已落盘修改 (" + c.applied + ")";
    } else if (c.resolved > 0) {
      meta = c.resolved + " 已验收";
    }

    pillEl.className = cls;
    pillEl.innerHTML =
      '<span class="tt-ann-dot"></span>' +
      ICONS.pen +
      '<span>' + esc(label) + '</span>' +
      (meta ? '<span class="tt-ann-pill-meta">' + esc(meta) + '</span>' : '') +
      (extraCount ? '<span class="tt-ann-pill-count">' + esc(extraCount) + '</span>' : '');
  }

  function renderDrawer() {
    if (!drawerEl) return;
    const prevPageInput = document.getElementById("tt-ann-page-input");
    const draftText = prevPageInput ? prevPageInput.value : "";
    const wasPageFocused = prevPageInput && document.activeElement === prevPageInput;
    drawerEl.classList.toggle("is-open", state.drawerOpen);
    const c = computeCounts();
    const claims = state.annotations.filter(function (a) { return a.status === "claimed"; });
    const filtered = state.annotations.filter(function (a) {
      return state.filter === "all" ? true : a.status === state.filter;
    }).slice().reverse();

    const filterDefs = [
      ["all", "全部", c.total],
      ["pending", "待接管", c.pending],
      ["claimed", "编辑中", c.claimed],
      ["applied", "已修改", c.applied],
      ["resolved", "已验收", c.resolved]
    ];

    let liveHtml = "";
    if (claims.length) {
      const top = claims[0];
      liveHtml =
        '<div class="tt-ann-live-banner">' +
        '<span class="tt-ann-dot"></span>' +
        '<span>Agent 已接管编辑中 · ' + esc(top.claimed_by || "agent") +
        ' · <span data-tt-elapsed="' + esc(top.claimed_at || top.updated_at) + '">' +
        esc(formatElapsed(top.claimed_at || top.updated_at)) + '</span>' +
        (claims.length > 1 ? '（共 ' + claims.length + ' 条）' : '') + '</span>' +
        '</div>';
    }

    let pageComposerHtml = "";
    if (state.pageComposerOpen) {
      const anchor = findVisibleHeading() || PAGE_PATH;
      pageComposerHtml =
        '<div class="tt-ann-page-composer">' +
        '<div class="tt-ann-anchor-chip">章节：' + esc(anchor) + '</div>' +
        '<div id="tt-ann-page-route-slot">' + renderTargetRouteBar("tt-ann-page-target", state.pageTargetAgentId) + '</div>' +
        '<textarea class="tt-ann-textarea" id="tt-ann-page-input" placeholder="输入整页或当前章节的修改意见… (Cmd/Ctrl+Enter 提交)"></textarea>' +
        '<div id="tt-ann-page-err" class="tt-ann-error" style="display:none"></div>' +
        '<div class="tt-ann-composer-foot">' +
        '<span class="tt-ann-hint">无需划选文字，直接提建议</span>' +
        '<div style="display:flex;gap:6px">' +
        '<button type="button" class="tt-ann-btn" data-tt-act="cancel-page">取消</button>' +
        '<button type="button" class="tt-ann-btn tt-ann-btn--primary" data-tt-act="submit-page">提交批注</button>' +
        '</div></div></div>';
    }

    const cardsHtml = filtered.length ? filtered.map(renderCard).join("") :
      '<div class="tt-ann-empty">当前筛选下暂无批注。<br>划选页面任意文字即可发起批注，或点击右上角「整页批注」。</div>';

    drawerEl.innerHTML =
      '<div class="tt-ann-drawer-head">' +
      '<div class="tt-ann-drawer-title-wrap">' +
      '<h2 class="tt-ann-drawer-title">页面批注</h2>' +
      '<span class="tt-ann-page-chip" title="' + esc(PAGE_PATH) + '">' + esc(PAGE_PATH) + '</span>' +
      '</div>' +
      '<div class="tt-ann-drawer-actions">' +
      '<button type="button" class="tt-ann-btn" data-tt-act="toggle-page-composer">' + ICONS.plus + '<span>整页批注</span></button>' +
      '<button type="button" class="tt-ann-icon-btn" data-tt-act="close-drawer" aria-label="关闭抽屉">' + ICONS.close + '</button>' +
      '</div></div>' +
      liveHtml +
      '<div class="tt-ann-filters">' +
      filterDefs.map(function (f) {
        return '<button type="button" class="tt-ann-filter-btn' + (state.filter === f[0] ? ' is-active' : '') +
          '" data-tt-filter="' + f[0] + '">' + f[1] + ' ' + f[2] + '</button>';
      }).join("") +
      '</div>' +
      pageComposerHtml +
      '<div class="tt-ann-drawer-list">' + cardsHtml + '</div>';

    if (state.pageComposerOpen && draftText) {
      const nextInp = document.getElementById("tt-ann-page-input");
      if (nextInp) {
        nextInp.value = draftText;
        if (wasPageFocused) nextInp.focus();
      }
    }
    if (state.focusedAnnId) {
      const card = drawerEl.querySelector('[data-tt-card="' + state.focusedAnnId + '"]');
      if (card) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  function renderCard(ann) {
    const st = ann.status || "pending";
    const focused = state.focusedAnnId === ann.annotation_id ? " is-focused" : "";
    const quoteHtml = ann.selected_text
      ? '<div class="tt-ann-quote">' + esc(ann.selected_text.slice(0, 220)) + (ann.selected_text.length > 220 ? "…" : "") + '</div>'
      : '';
    const anchorHtml = ann.heading_anchor
      ? '<div class="tt-ann-anchor-chip">' + esc(ann.heading_anchor) + '</div>'
      : '';
    const claimedHtml = st === "claimed"
      ? '<div class="tt-ann-card-meta">接管者：' + esc(ann.claimed_by || "agent") +
        ' · 已编辑 <span data-tt-elapsed="' + esc(ann.claimed_at || ann.updated_at) + '">' +
        esc(formatElapsed(ann.claimed_at || ann.updated_at)) + '</span></div>'
      : '';
    const summaryHtml = (st === "applied" || st === "resolved") && ann.applied_summary
      ? '<div class="tt-ann-card-summary"><strong>修改说明</strong>' +
        (ann.applied_by ? ' (' + esc(ann.applied_by) + ')' : '') + '：' + esc(ann.applied_summary) + '</div>'
      : '';

    const locateBtn = (st !== "resolved" && ann.selected_text)
      ? '<button type="button" class="tt-ann-btn" data-tt-act="locate" data-tt-id="' + esc(ann.annotation_id) + '">' + ICONS.target + '<span>定位高亮</span></button>'
      : '<span></span>';
    const resolveBtn = st !== "resolved"
      ? '<button type="button" class="tt-ann-btn ' + (st === "applied" ? 'tt-ann-btn--emerald' : '') +
        '" data-tt-act="resolve" data-tt-id="' + esc(ann.annotation_id) + '">' + ICONS.check + '<span>已验收 Resolve</span></button>'
      : '<span class="tt-ann-hint">验收于 ' + esc(formatShortTime(ann.resolved_at)) + '</span>';

    const targetLbl = ann.target_agent_name || ann.target_agent_id;
    const agentPills = [];
    if (targetLbl) {
      agentPills.push('<span class="tt-ann-agent-tag tt-ann-agent-tag--target" title="路由目标 Agent">目标 · ' + esc(targetLbl) + '</span>');
    }
    if (ann.claimed_by) {
      agentPills.push('<span class="tt-ann-agent-tag tt-ann-agent-tag--claimed" title="接管执行 Agent">接管 · ' + esc(ann.claimed_by) + '</span>');
    }
    const agentsRowHtml = agentPills.length
      ? '<div class="tt-ann-card-agents">' + agentPills.join("") + '</div>'
      : '';

    return (
      '<article class="tt-ann-card' + focused + '" data-tt-card="' + esc(ann.annotation_id) + '">' +
      '<div class="tt-ann-card-head">' +
      '<span class="tt-ann-card-id">' + esc(ann.annotation_id) + '</span>' +
      '<span class="tt-ann-badge tt-ann-badge--' + esc(st) + '">' + esc(STATUS_LABELS[st] || st) + '</span>' +
      '<span class="tt-ann-card-time">' + esc(formatShortTime(ann.created_at)) + '</span>' +
      '</div>' +
      agentsRowHtml +
      anchorHtml +
      quoteHtml +
      '<p class="tt-ann-card-comment">' + esc(ann.comment) + '</p>' +
      claimedHtml +
      summaryHtml +
      '<div class="tt-ann-card-foot">' + locateBtn + resolveBtn + '</div>' +
      '</article>'
    );
  }

  function positionPopover(rect, isForm) {
    const w = isForm ? Math.min(360, window.innerWidth - 24) : 184;
    const h = isForm ? 286 : 38;
    const left = Math.max(12, Math.min(window.innerWidth - w - 12, rect.left + (rect.width - w) / 2));
    let top = rect.top - h - 10;
    if (top < 12) top = Math.min(window.innerHeight - h - 12, rect.bottom + 10);
    if (top < 12) top = 12;
    popoverEl.style.left = Math.round(left) + "px";
    popoverEl.style.top = Math.round(top) + "px";
  }

  function hidePopover() {
    state.popoverMode = "hidden";
    state.activeSelection = null;
    if (popoverEl) {
      popoverEl.classList.remove("is-open");
      popoverEl.innerHTML = "";
    }
  }

  function showSelectionButton(selInfo) {
    state.activeSelection = selInfo;
    state.popoverMode = "button";
    popoverEl.innerHTML =
      '<button type="button" class="tt-ann-trigger-btn" data-tt-act="open-form">' +
      ICONS.pen + '<span>批注 / 提修改意见</span></button>';
    popoverEl.classList.add("is-open");
    positionPopover(selInfo.rect, false);
  }

  function showSelectionForm() {
    if (!state.activeSelection) return;
    const s = state.activeSelection;
    state.popoverMode = "form";
    state.selTargetAgentId = "";
    popoverEl.innerHTML =
      '<div class="tt-ann-composer">' +
      '<div class="tt-ann-composer-head">' +
      '<span class="tt-ann-composer-title">' + ICONS.pen + '<span>新增划词批注</span></span>' +
      '<button type="button" class="tt-ann-icon-btn" data-tt-act="close-popover" aria-label="关闭">' + ICONS.close + '</button>' +
      '</div>' +
      '<div id="tt-ann-sel-route-slot">' + renderTargetRouteBar("tt-ann-sel-target", state.selTargetAgentId) + '</div>' +
      (s.headingAnchor ? '<div class="tt-ann-anchor-chip">' + esc(s.headingAnchor) + '</div>' : '') +
      '<div class="tt-ann-quote">' + esc(s.selectedText.slice(0, 180)) + (s.selectedText.length > 180 ? "…" : "") + '</div>' +
      '<textarea class="tt-ann-textarea" id="tt-ann-sel-input" placeholder="输入修改建议或批注… (Cmd/Ctrl+Enter 提交)"></textarea>' +
      '<div id="tt-ann-sel-err" class="tt-ann-error" style="display:none"></div>' +
      '<div class="tt-ann-composer-foot">' +
      '<span class="tt-ann-hint">Cmd/Ctrl + Enter 快捷提交</span>' +
      '<div style="display:flex;gap:6px">' +
      '<button type="button" class="tt-ann-btn" data-tt-act="close-popover">取消</button>' +
      '<button type="button" class="tt-ann-btn tt-ann-btn--primary" data-tt-act="submit-sel">提交</button>' +
      '</div></div></div>';
    popoverEl.classList.add("is-open");
    positionPopover(s.rect, true);
    refreshAgentRouting();
    const input = document.getElementById("tt-ann-sel-input");
    if (input) input.focus();
  }

  function locateAnnotationMark(annId) {
    const mark = document.querySelector('mark.tt-ann-mark[data-tt-ann-id="' + CSS.escape(annId) + '"]');
    if (!mark) return;
    mark.scrollIntoView({ behavior: "smooth", block: "center" });
    const allMarks = document.querySelectorAll('mark.tt-ann-mark[data-tt-ann-id="' + CSS.escape(annId) + '"]');
    allMarks.forEach(function (m) { m.classList.add("tt-ann-mark--flash"); });
    window.setTimeout(function () {
      allMarks.forEach(function (m) { m.classList.remove("tt-ann-mark--flash"); });
    }, 1800);
  }

  function showToast(title, detail) {
    if (!toastEl) return;
    toastEl.innerHTML =
      '<span style="flex:0 0 auto;margin-top:2px">' + ICONS.spark + '</span>' +
      '<div class="tt-ann-toast-body">' +
      '<div class="tt-ann-toast-title">' + esc(title) + '</div>' +
      (detail ? '<div>' + esc(detail) + '</div>' : '') +
      '</div>' +
      '<button type="button" class="tt-ann-icon-btn tt-ann-toast-close" data-tt-act="close-toast" aria-label="关闭通知">' + ICONS.close + '</button>';
    toastEl.classList.add("is-open");
    window.clearTimeout(toastEl._hideTimer);
    toastEl._hideTimer = window.setTimeout(function () {
      toastEl.classList.remove("is-open");
    }, 7500);
  }

  async function refreshAnnotations() {
    const q = new URLSearchParams({ path: PAGE_PATH });
    const data = await apiFetch("/api/annotations?" + q.toString());
    state.annotations = Array.isArray(data.annotations) ? data.annotations : [];
    renderPill();
    renderDrawer();
    applyMarks();
  }

  async function submitAnnotation(payload, errElId, onSuccess) {
    if (state.submitting) return;
    const errEl = document.getElementById(errElId);
    if (errEl) errEl.style.display = "none";
    const comment = String(payload.comment || "").trim();
    if (!comment) {
      if (errEl) {
        errEl.textContent = "请先输入批注或修改建议内容。";
        errEl.style.display = "block";
      }
      return;
    }
    state.submitting = true;
    try {
      const explicitAgentId = String(payload.target_agent_id || "").trim();
      const hasManagedRoute = Boolean(explicitAgentId || (state.docRoute && state.docRoute.agent_id));
      const reqBody = {
        page_path: PAGE_PATH,
        selected_text: payload.selected_text || "",
        context_before: payload.context_before || "",
        context_after: payload.context_after || "",
        heading_anchor: payload.heading_anchor || "",
        comment: comment,
        author: "human",
        target_node_id: DEFAULT_NODE,
        target_conversation_id: hasManagedRoute ? "" : DEFAULT_CONV
      };
      if (explicitAgentId) reqBody.target_agent_id = explicitAgentId;
      await apiFetch("/api/annotations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(reqBody)
      });
      if (onSuccess) onSuccess();
      await refreshAnnotations();
      await pollOnce(true);
    } catch (err) {
      if (errEl) {
        errEl.textContent = "提交失败：" + (err && err.message ? err.message : String(err));
        errEl.style.display = "block";
      }
    } finally {
      state.submitting = false;
    }
  }

  async function resolveAnnotationById(annId) {
    try {
      await apiFetch("/api/annotations/" + encodeURIComponent(annId) + "/resolve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      });
      await refreshAnnotations();
      await pollOnce(true);
    } catch (err) {
      showToast("验收操作失败", err && err.message ? err.message : String(err));
    }
  }

  function triggerSeamlessReload(versionData) {
    const summary = versionData && versionData.latest_applied && versionData.latest_applied.applied_summary
      ? String(versionData.latest_applied.applied_summary)
      : "";
    try {
      sessionStorage.setItem(RELOAD_KEY, JSON.stringify({
        scrollY: window.scrollY || window.pageYOffset || 0,
        hash: window.location.hash || "",
        summary: summary,
        ts: Date.now()
      }));
    } catch (_) {
      // sessionStorage may be unavailable in restricted contexts
    }
    window.location.reload();
  }

  function restoreAfterReload() {
    let raw = null;
    try {
      raw = sessionStorage.getItem(RELOAD_KEY);
      if (raw) sessionStorage.removeItem(RELOAD_KEY);
    } catch (_) {
      return;
    }
    if (!raw) return;
    try {
      const saved = JSON.parse(raw);
      if (!saved || (Date.now() - Number(saved.ts || 0)) > 30000) return;
      if (saved.hash && saved.hash !== window.location.hash) {
        try { window.history.replaceState(null, "", saved.hash); } catch (_) {}
      }
      const targetY = Number(saved.scrollY) || 0;
      const restoreScroll = function () { window.scrollTo(0, targetY); };
      window.requestAnimationFrame(function () {
        restoreScroll();
        window.setTimeout(restoreScroll, 120);
      });
      showToast("文档已自动更新", saved.summary || "检测到磁盘文件变更，已为你无感刷新并保留阅读位置。");
    } catch (_) {}
  }

  async function pollOnce(syncOnly) {
    if (document.hidden && !syncOnly) return;
    try {
      const q = new URLSearchParams({ path: PAGE_PATH });
      const ver = await apiFetch("/api/docs/version?" + q.toString());
      state.version = ver;
      const newSha = String(ver.sha256 || "");
      const newHash = String(ver.annotations_hash || "");
      if (!syncOnly && state.lastSha && newSha && newSha !== state.lastSha) {
        triggerSeamlessReload(ver);
        return;
      }
      if (newSha) state.lastSha = newSha;
      if (!syncOnly && newHash && newHash !== state.lastAnnHash) {
        state.lastAnnHash = newHash;
        await refreshAnnotations();
      } else if (newHash) {
        state.lastAnnHash = newHash;
      }
    } catch (_) {
      // Transient offline hiccup: retry next tick silently
    }
  }

  function handleSelectionChange() {
    if (state.popoverMode === "form") return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      if (state.popoverMode === "button") hidePopover();
      return;
    }
    const range = sel.getRangeAt(0);
    const portalEl = document.getElementById("tt-portal-root");
    if (rootEl && (rootEl.contains(range.startContainer) || rootEl.contains(range.endContainer))) {
      return;
    }
    if (portalEl && (portalEl.contains(range.startContainer) || portalEl.contains(range.endContainer))) {
      return;
    }
    const text = sel.toString().trim();
    if (text.length < 2) {
      if (state.popoverMode === "button") hidePopover();
      return;
    }
    const rect = range.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) return;
    const ctx = extractContextFromRange(range);
    const heading = findNearestHeading(range.startContainer);
    showSelectionButton({
      selectedText: text,
      contextBefore: ctx.before,
      contextAfter: ctx.after,
      headingAnchor: heading,
      rect: { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height }
    });
  }

  function bindEvents() {
    pillEl.addEventListener("click", function () {
      state.drawerOpen = !state.drawerOpen;
      if (state.drawerOpen) refreshAgentRouting();
      renderDrawer();
    });

    document.addEventListener("mouseup", function (e) {
      if (rootEl && rootEl.contains(e.target)) return;
      window.setTimeout(handleSelectionChange, 10);
    });

    document.addEventListener("keyup", function (e) {
      if (e.key === "Escape") {
        if (state.popoverMode !== "hidden") hidePopover();
        else if (state.drawerOpen) { state.drawerOpen = false; renderDrawer(); }
        return;
      }
      if (rootEl && rootEl.contains(e.target)) return;
      if (e.shiftKey || e.key === "ArrowLeft" || e.key === "ArrowRight") {
        window.setTimeout(handleSelectionChange, 10);
      }
    });

    document.addEventListener("mousedown", function (e) {
      if (rootEl && rootEl.contains(e.target)) return;
      if (state.popoverMode === "button") hidePopover();
    });

    document.addEventListener("click", function (e) {
      const mark = e.target && e.target.closest ? e.target.closest("mark.tt-ann-mark") : null;
      if (mark && mark.dataset.ttAnnId) {
        state.focusedAnnId = mark.dataset.ttAnnId;
        state.filter = "all";
        state.drawerOpen = true;
        renderDrawer();
      }
    });

    rootEl.addEventListener("click", function (e) {
      const filterBtn = e.target.closest("[data-tt-filter]");
      if (filterBtn) {
        state.filter = filterBtn.getAttribute("data-tt-filter") || "all";
        renderDrawer();
        return;
      }
      const actBtn = e.target.closest("[data-tt-act]");
      if (!actBtn) return;
      const act = actBtn.getAttribute("data-tt-act");
      if (act === "open-form") showSelectionForm();
      else if (act === "close-popover") hidePopover();
      else if (act === "close-drawer") { state.drawerOpen = false; renderDrawer(); }
      else if (act === "close-toast") toastEl.classList.remove("is-open");
      else if (act === "toggle-page-composer") {
        state.pageComposerOpen = !state.pageComposerOpen;
        if (state.pageComposerOpen) {
          state.pageTargetAgentId = "";
          refreshAgentRouting();
        }
        renderDrawer();
        if (state.pageComposerOpen) {
          const inp = document.getElementById("tt-ann-page-input");
          if (inp) inp.focus();
        }
      } else if (act === "cancel-page") { state.pageComposerOpen = false; renderDrawer(); }
      else if (act === "submit-sel" && state.activeSelection) {
        const inp = document.getElementById("tt-ann-sel-input");
        const selEl = document.getElementById("tt-ann-sel-target");
        submitAnnotation({
          selected_text: state.activeSelection.selectedText,
          context_before: state.activeSelection.contextBefore,
          context_after: state.activeSelection.contextAfter,
          heading_anchor: state.activeSelection.headingAnchor,
          comment: inp ? inp.value : "",
          target_agent_id: selEl ? selEl.value : ""
        }, "tt-ann-sel-err", function () {
          state.selTargetAgentId = "";
          hidePopover();
          state.drawerOpen = true;
        });
      } else if (act === "submit-page") {
        const inp = document.getElementById("tt-ann-page-input");
        const selEl = document.getElementById("tt-ann-page-target");
        submitAnnotation({
          selected_text: "",
          heading_anchor: findVisibleHeading() || PAGE_PATH,
          comment: inp ? inp.value : "",
          target_agent_id: selEl ? selEl.value : ""
        }, "tt-ann-page-err", function () {
          state.pageTargetAgentId = "";
          state.pageComposerOpen = false;
        });
      } else if (act === "locate") {
        const id = actBtn.getAttribute("data-tt-id");
        if (id) { state.focusedAnnId = id; renderDrawer(); locateAnnotationMark(id); }
      } else if (act === "resolve") {
        const id = actBtn.getAttribute("data-tt-id");
        if (id) resolveAnnotationById(id);
      }
    });

    rootEl.addEventListener("change", function (e) {
      const sel = e.target && e.target.closest ? e.target.closest(".tt-ann-target-select") : null;
      if (!sel) return;
      if (sel.id === "tt-ann-sel-target") state.selTargetAgentId = sel.value || "";
      else if (sel.id === "tt-ann-page-target") state.pageTargetAgentId = sel.value || "";
      const bar = sel.closest(".tt-ann-route-bar");
      const nameEl = bar && bar.querySelector(".tt-ann-route-name");
      if (nameEl) {
        const picked = state.managedAgents.find(function (a) { return a.agent_id === sel.value; });
        const autoName = (state.docRoute && (state.docRoute.display_name || state.docRoute.agent_id)) || "未匹配默认";
        nameEl.textContent = picked ? (picked.display_name || picked.agent_id) : autoName;
      }
    });

    rootEl.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        if (e.target && e.target.id === "tt-ann-sel-input") {
          e.preventDefault();
          const btn = popoverEl.querySelector('[data-tt-act="submit-sel"]');
          if (btn) btn.click();
        } else if (e.target && e.target.id === "tt-ann-page-input") {
          e.preventDefault();
          const btn = drawerEl.querySelector('[data-tt-act="submit-page"]');
          if (btn) btn.click();
        }
      }
    });

    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) pollOnce(false);
    });
  }

  async function boot() {
    mountShell();
    bindEvents();
    restoreAfterReload();
    await pollOnce(true);
    await refreshAnnotations();
    refreshAgentRouting();
    state.pollTimer = window.setInterval(function () { pollOnce(false); }, POLL_MS);
    state.clockTimer = window.setInterval(function () {
      if (document.hidden) return;
      if (state.annotations.some(function (a) { return a.status === "claimed"; })) {
        renderPill();
        if (state.drawerOpen && drawerEl) {
          drawerEl.querySelectorAll("[data-tt-elapsed]").forEach(function (el) {
            el.textContent = formatElapsed(el.getAttribute("data-tt-elapsed"));
          });
        }
      }
    }, 1000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
