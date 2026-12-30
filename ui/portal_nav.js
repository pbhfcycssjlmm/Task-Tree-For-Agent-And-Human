/* SPDX-License-Identifier: Apache-2.0 */
/* Task-Tree Pluggable Portal Topbar & Hub Controller (Vanilla JS, zero deps) */
(function () {
  "use strict";
  if (window.__TT_PORTAL_INIT__ || window.__TASKTREE_SNAPSHOT__) return;
  window.__TT_PORTAL_INIT__ = true;

  const COLLAPSE_KEY = "tt_portal_bar_collapsed_v1";
  const POLL_MS = 5000;
  const HUB_POLL_MS = 10000;

  const ICONS = {
    grid: '<svg width="12" height="12" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="2.5" y="2.5" width="6" height="6" rx="1.4"/><rect x="11.5" y="2.5" width="6" height="6" rx="1.4"/><rect x="2.5" y="11.5" width="6" height="6" rx="1.4"/><rect x="11.5" y="11.5" width="6" height="6" rx="1.4"/></svg>',
    chevDown: '<svg width="12" height="12" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 7.5 10 12.5 15 7.5"/></svg>',
    chevUp: '<svg width="12" height="12" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5 10 7.5 15 12.5"/></svg>'
  };

  const state = {
    portal: null,
    isCompactDefault: false,
    collapsed: false,
    openMenuKey: "",
    rootEl: null,
    spacerEl: null,
    menuEl: null
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function currentPath() {
    return decodeURIComponent(window.location.pathname || "/");
  }

  function matchesCompact(compactPaths) {
    const p = currentPath();
    if (!Array.isArray(compactPaths)) return false;
    return compactPaths.some(function (pat) {
      const s = String(pat || "").trim();
      return s && p.indexOf(s) !== -1;
    });
  }

  function isHrefActive(href) {
    if (!href) return false;
    const cur = currentPath();
    if (href === "/") return cur === "/" || cur === "/index.html";
    return cur === href || cur === href.replace(/\/$/, "");
  }

  function isTabActive(tab) {
    if (!tab) return false;
    const cur = currentPath();
    if (isHrefActive(tab.href)) return true;
    if (Array.isArray(tab.match_prefixes)) {
      for (let i = 0; i < tab.match_prefixes.length; i++) {
        const pref = String(tab.match_prefixes[i] || "");
        if (pref && cur.indexOf(pref) === 0) return true;
      }
    }
    if (Array.isArray(tab.items)) {
      for (let i = 0; i < tab.items.length; i++) {
        if (isHrefActive(tab.items[i].href)) return true;
      }
    }
    return false;
  }

  function renderAnnBadgeHtml(counts) {
    if (!counts) return "";
    const pending = Number(counts.pending || 0);
    const claimed = Number(counts.claimed || 0);
    const applied = Number(counts.applied || 0);
    if (claimed > 0 && pending > 0) {
      return '<span class="tt-portal-badge tt-portal-badge--claimed" title="有待接管与 Agent 正在编辑的批注"><span class="tt-portal-dot"></span>待接管 ' + pending + " · 编辑中 " + claimed + "</span>";
    }
    if (claimed > 0) {
      return '<span class="tt-portal-badge tt-portal-badge--claimed" title="Agent 正在编辑批注"><span class="tt-portal-dot"></span>编辑中 ' + claimed + "</span>";
    }
    if (pending > 0) {
      return '<span class="tt-portal-badge tt-portal-badge--pending" title="有待接管批注"><span class="tt-portal-dot"></span>待接管 ' + pending + "</span>";
    }
    if (applied > 0) {
      return '<span class="tt-portal-badge tt-portal-badge--applied" title="Agent 已修改待验收"><span class="tt-portal-dot"></span>待验收 ' + applied + "</span>";
    }
    return "";
  }

  function setOffset(px) {
    document.documentElement.style.setProperty("--tt-portal-offset", px + "px");
    if (px > 0) {
      if (!state.spacerEl) {
        state.spacerEl = document.createElement("div");
        state.spacerEl.id = "tt-portal-spacer";
        state.spacerEl.className = "tt-portal-spacer";
        state.spacerEl.setAttribute("aria-hidden", "true");
        if (document.body.firstChild) {
          document.body.insertBefore(state.spacerEl, document.body.firstChild);
        } else {
          document.body.appendChild(state.spacerEl);
        }
      }
      state.spacerEl.style.height = px + "px";
    } else if (state.spacerEl && state.spacerEl.parentNode) {
      state.spacerEl.parentNode.removeChild(state.spacerEl);
      state.spacerEl = null;
    }
  }

  function closeMenu() {
    state.openMenuKey = "";
    if (state.menuEl) {
      state.menuEl.hidden = true;
      state.menuEl.innerHTML = "";
    }
    if (state.rootEl) {
      state.rootEl.querySelectorAll(".is-open").forEach(function (el) {
        el.classList.remove("is-open");
        el.setAttribute("aria-expanded", "false");
      });
    }
  }

  function positionMenu(anchorEl) {
    if (!state.menuEl || !anchorEl) return;
    const rect = anchorEl.getBoundingClientRect();
    state.menuEl.hidden = false;
    const mw = state.menuEl.offsetWidth || 260;
    let left = rect.left;
    if (left + mw > window.innerWidth - 12) {
      left = Math.max(12, window.innerWidth - mw - 12);
    }
    const top = Math.min(window.innerHeight - 60, rect.bottom + 6);
    state.menuEl.style.left = left + "px";
    state.menuEl.style.top = top + "px";
  }

  function openTabMenu(tab, anchorEl) {
    const key = "tab:" + tab.id;
    if (state.openMenuKey === key) {
      closeMenu();
      return;
    }
    closeMenu();
    state.openMenuKey = key;
    anchorEl.classList.add("is-open");
    anchorEl.setAttribute("aria-expanded", "true");
    const items = Array.isArray(tab.items) ? tab.items : [];
    state.menuEl.innerHTML = items.map(function (it) {
      const active = isHrefActive(it.href) ? " is-active" : "";
      const tag = it.tag ? '<span class="tt-portal-menu-item-meta">' + esc(it.tag) + "</span>" : "";
      return '<a class="tt-portal-menu-item' + active + '" href="' + esc(it.href) + '"><span>' + esc(it.label) + "</span>" + tag + "</a>";
    }).join("");
    positionMenu(anchorEl);
  }

  function openCompactMenu(anchorEl) {
    const key = "compact";
    if (state.openMenuKey === key) {
      closeMenu();
      return;
    }
    closeMenu();
    state.openMenuKey = key;
    anchorEl.classList.add("is-open");
    anchorEl.setAttribute("aria-expanded", "true");
    const tabs = (state.portal && state.portal.tabs) || [];
    const counts = (state.portal && state.portal.annotation_counts) || {};
    const parts = [];
    tabs.forEach(function (tab) {
      const active = isTabActive(tab) ? " is-active" : "";
      const badge = tab.show_annotation_badge ? renderAnnBadgeHtml(counts) : "";
      parts.push('<a class="tt-portal-menu-item' + active + '" href="' + esc(tab.href) + '"><span>' + esc(tab.label) + "</span>" + badge + "</a>");
      if (Array.isArray(tab.items) && tab.items.length) {
        parts.push('<div class="tt-portal-menu-group-label">' + esc(tab.label) + " · 页面</div>");
        tab.items.forEach(function (it) {
          const iAct = isHrefActive(it.href) ? " is-active" : "";
          const meta = it.tag ? '<span class="tt-portal-menu-item-meta">' + esc(it.tag) + "</span>" : "";
          parts.push('<a class="tt-portal-menu-item' + iAct + '" href="' + esc(it.href) + '" style="padding-left:18px"><span>' + esc(it.label) + "</span>" + meta + "</a>");
        });
        parts.push('<div class="tt-portal-menu-sep"></div>');
      }
    });
    if (!state.isCompactDefault) {
      parts.push('<button type="button" class="tt-portal-menu-action" data-ttp-act="expand"><span>展开顶部工作台栏</span>' + ICONS.chevDown + "</button>");
    }
    state.menuEl.innerHTML = parts.join("");
    positionMenu(anchorEl);
  }

  function renderNav() {
    if (!state.portal || !state.portal.enabled) return;
    if (!state.rootEl) {
      state.rootEl = document.createElement("div");
      state.rootEl.id = "tt-portal-root";
      document.body.appendChild(state.rootEl);
    }
    closeMenu();
    const tabs = state.portal.tabs || [];
    const counts = state.portal.annotation_counts || {};
    const brand = state.portal.brand || "Workbench";

    if (state.collapsed) {
      setOffset(0);
      const hasBadge = (counts.claimed > 0 || counts.pending > 0);
      const dotCls = counts.claimed > 0 ? "tt-portal-badge--claimed" : "tt-portal-badge--pending";
      const miniDot = hasBadge ? '<span class="' + dotCls + '" style="display:inline-flex;padding:0;border:0;background:transparent"><span class="tt-portal-dot"></span></span>' : "";
      state.rootEl.innerHTML =
        '<button type="button" class="tt-portal-compact-btn" data-ttp-act="compact-menu" aria-haspopup="true" aria-expanded="false">' +
        ICONS.grid + "<span>工作台</span>" + miniDot + ICONS.chevDown +
        '</button><div class="tt-portal-menu" id="tt-portal-menu" hidden></div>';
      state.menuEl = document.getElementById("tt-portal-menu");
      return;
    }

    setOffset(42);
    const tabsHtml = tabs.map(function (tab) {
      const active = isTabActive(tab);
      const hasItems = Array.isArray(tab.items) && tab.items.length > 0;
      const badge = tab.show_annotation_badge ? '<span data-ttp-badge="' + esc(tab.id) + '">' + renderAnnBadgeHtml(counts) + "</span>" : "";
      const cls = "tt-portal-tab" + (active ? " is-active" : "") + (hasItems ? " has-menu" : "");
      let html = '<div class="tt-portal-tab-wrap"><a class="' + cls + '" href="' + esc(tab.href) + '">' +
        "<span>" + esc(tab.label) + "</span>" + badge + "</a>";
      if (hasItems) {
        html += '<button type="button" class="tt-portal-caret-btn' + (active ? " is-active" : "") +
          '" data-ttp-tab-menu="' + esc(tab.id) + '" aria-label="展开 ' + esc(tab.label) + ' 子页面" aria-haspopup="true" aria-expanded="false">' +
          ICONS.chevDown + "</button>";
      }
      return html + "</div>";
    }).join("");

    state.rootEl.innerHTML =
      '<nav class="tt-portal-bar" aria-label="全局工作台导航">' +
      '<div class="tt-portal-left">' +
      '<a class="tt-portal-brand" href="/"><span class="tt-portal-brand-ico">' + ICONS.grid + "</span><span>" + esc(brand) + "</span></a>" +
      '<div class="tt-portal-tabs">' + tabsHtml + "</div></div>" +
      '<div class="tt-portal-right">' +
      '<button type="button" class="tt-portal-collapse-btn" data-ttp-act="collapse" title="收起为左上角胶囊">' + ICONS.chevUp + "<span>收起</span></button>" +
      '</div></nav><div class="tt-portal-menu" id="tt-portal-menu" hidden></div>';
    state.menuEl = document.getElementById("tt-portal-menu");
  }

  function updateLiveBadges(counts) {
    if (!state.rootEl || !counts) return;
    const html = renderAnnBadgeHtml(counts);
    state.rootEl.querySelectorAll("[data-ttp-badge]").forEach(function (el) {
      el.innerHTML = html;
    });
  }

  function bindGlobalEvents() {
    document.addEventListener("click", function (e) {
      if (!state.rootEl) return;
      const target = e.target;
      const actBtn = target && target.closest ? target.closest("[data-ttp-act]") : null;
      if (actBtn && state.rootEl.contains(actBtn)) {
        const act = actBtn.getAttribute("data-ttp-act");
        if (act === "collapse") {
          state.collapsed = true;
          try { sessionStorage.setItem(COLLAPSE_KEY, "1"); } catch (_) {}
          renderNav();
        } else if (act === "expand") {
          state.collapsed = false;
          try { sessionStorage.removeItem(COLLAPSE_KEY); } catch (_) {}
          renderNav();
        } else if (act === "compact-menu") {
          openCompactMenu(actBtn);
        }
        return;
      }
      const tabBtn = target && target.closest ? target.closest("[data-ttp-tab-menu]") : null;
      if (tabBtn && state.rootEl.contains(tabBtn)) {
        const tid = tabBtn.getAttribute("data-ttp-tab-menu");
        const tab = (state.portal.tabs || []).find(function (t) { return String(t.id) === tid; });
        if (tab) openTabMenu(tab, tabBtn);
        return;
      }
      if (state.menuEl && !state.menuEl.hidden && !state.menuEl.contains(target)) {
        closeMenu();
      }
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.openMenuKey) closeMenu();
    });

    window.addEventListener("resize", function () {
      if (state.openMenuKey) closeMenu();
    });
  }

  /* Generic Hub Page Hydration (/portal/<tab_id>) */
  const STATUS_TEXT = {
    in_progress: "进行中",
    pending: "待办",
    paused: "暂停",
    blocked: "阻塞",
    preempted: "已挂起",
    done: "已完成"
  };

  const STATUS_RANK = {
    in_progress: 0,
    blocked: 1,
    preempted: 2,
    pending: 3,
    paused: 4,
    done: 5
  };

  const ANN_STATUS_TEXT = {
    claimed: "Agent 编辑中",
    pending: "待接管",
    applied: "待验收",
    resolved: "已验收"
  };

  function docFormatLabel(href) {
    const clean = String(href || "").split("?")[0].split("#")[0].toLowerCase();
    if (clean.endsWith(".md")) return "MD";
    if (clean.endsWith(".html") || clean.endsWith(".htm")) return "HTML";
    if (clean.endsWith(".json")) return "JSON";
    return "DOC";
  }

  function renderHubTasks(hubCfg, stateData) {
    const box = document.getElementById("tt-portal-hub-tasks");
    const meta = document.getElementById("tt-portal-hub-tasks-meta");
    if (!box) return;
    const nodesMap = (stateData && stateData.tree && stateData.tree.nodes) || {};
    const rollups = (stateData && stateData.rollups) || {};
    const filterTags = Array.isArray(hubCfg.filter_tags) ? hubCfg.filter_tags.map(String) : [];
    const nodes = Object.keys(nodesMap).map(function (k) { return nodesMap[k]; }).filter(function (n) {
      if (!n) return false;
      if (filterTags.length) {
        const ntags = Array.isArray(n.tags) ? n.tags.map(String) : [];
        return ntags.some(function (t) { return filterTags.indexOf(t) !== -1; });
      }
      return n.status === "in_progress" || n.status === "blocked" || n.status === "preempted";
    });
    nodes.sort(function (a, b) {
      const ra = STATUS_RANK[a.status] != null ? STATUS_RANK[a.status] : 9;
      const rb = STATUS_RANK[b.status] != null ? STATUS_RANK[b.status] : 9;
      if (ra !== rb) return ra - rb;
      return String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
    });
    const activeCnt = nodes.filter(function (n) { return n.status === "in_progress"; }).length;
    if (meta) {
      const tagHint = filterTags.length ? "标签: " + filterTags.join(", ") + " · " : "";
      meta.textContent = tagHint + activeCnt + " 进行中 / 共 " + nodes.length + " 项";
    }
    if (!nodes.length) {
      box.innerHTML = '<div class="tt-portal-hub-empty">当前筛选标签下暂无任务节点。</div>';
      return;
    }
    box.innerHTML = nodes.map(function (n) {
      const st = String(n.status || "pending");
      const r = rollups[n.id];
      const prog = r && r.total > 1 ? (r.done + "/" + r.total + " 子任务") : (n.priority || "P1");
      const model = n.metadata && n.metadata.model ? '<span class="tt-portal-hub-pill">' + esc(n.metadata.model) + "</span>" : "";
      const runningH = (n.handles || []).filter(function (h) { return h.status === "running"; });
      const handleTxt = runningH.length ? ("运行句柄: " + runningH[0].handle_id) : ((n.tags || []).slice(0, 3).join(" · "));
      return (
        '<a class="tt-portal-hub-task" href="/#node=' + encodeURIComponent(n.id) + '">' +
        '<div class="tt-portal-hub-task-top">' +
        '<span class="tt-portal-hub-id">' + esc(n.id) + "</span>" +
        '<span class="tt-portal-hub-st tt-portal-hub-st--' + esc(st) + '">' + esc(STATUS_TEXT[st] || st) + "</span>" +
        model + "</div>" +
        '<div class="tt-portal-hub-task-title">' + esc(n.title) + "</div>" +
        '<div class="tt-portal-hub-task-foot"><span>' + esc(handleTxt) + "</span><span>" + esc(prog) + "</span></div></a>"
      );
    }).join("");
  }

  function renderHubSections(hubCfg, portalData) {
    const box = document.getElementById("tt-portal-hub-sections");
    const meta = document.getElementById("tt-portal-hub-docs-meta");
    if (!box) return;
    let sections = Array.isArray(hubCfg.sections) ? hubCfg.sections : [];
    if (portalData && Array.isArray(portalData.tabs)) {
      const liveTab = portalData.tabs.find(function (t) { return String(t.id) === String(hubCfg.tab_id); });
      if (liveTab && Array.isArray(liveTab.sections)) sections = liveTab.sections;
    }
    let totalDocs = 0;
    sections.forEach(function (s) { totalDocs += Array.isArray(s.items) ? s.items.length : 0; });
    if (meta) meta.textContent = sections.length + " 组 · " + totalDocs + " 篇文档";
    if (!sections.length) {
      box.innerHTML = '<div class="tt-portal-hub-empty">暂未在 portal 配置中声明文档分组。</div>';
      return;
    }
    box.innerHTML = sections.map(function (sec) {
      const items = Array.isArray(sec.items) ? sec.items : [];
      const cards = items.map(function (it) {
        const href = String(it.href || "#");
        const fmt = it.format || docFormatLabel(href);
        const sub = it.summary ? '<div class="tt-portal-hub-doc-sub">' + esc(it.summary) + "</div>" : "";
        return (
          '<a class="tt-portal-hub-doc" href="' + esc(href) + '">' +
          '<div class="tt-portal-hub-doc-top">' +
          '<span class="tt-portal-hub-doc-title">' + esc(it.title || it.label || href) + "</span>" +
          '<span class="tt-portal-hub-fmt">' + esc(fmt) + "</span></div>" +
          sub +
          '<div class="tt-portal-hub-doc-path">' + esc(href) + "</div></a>"
        );
      }).join("");
      const desc = sec.description ? '<p class="tt-portal-hub-sec-desc">' + esc(sec.description) + "</p>" : "";
      return (
        '<div class="tt-portal-hub-sec">' +
        '<div class="tt-portal-hub-sec-head"><h3 class="tt-portal-hub-sec-title">' + esc(sec.title || "文档") + "</h3>" + desc + "</div>" +
        '<div class="tt-portal-hub-doc-grid">' + cards + "</div></div>"
      );
    }).join("");
  }

  function renderHubAnnotations(annResp) {
    const box = document.getElementById("tt-portal-hub-annotations");
    const meta = document.getElementById("tt-portal-hub-anns-meta");
    if (!box) return;
    const all = (annResp && Array.isArray(annResp.annotations)) ? annResp.annotations : [];
    const active = all.filter(function (a) { return a && a.status !== "resolved"; });
    const rank = { claimed: 0, pending: 1, applied: 2 };
    active.sort(function (a, b) {
      const ra = rank[a.status] != null ? rank[a.status] : 9;
      const rb = rank[b.status] != null ? rank[b.status] : 9;
      if (ra !== rb) return ra - rb;
      return String(b.updated_at || b.created_at || "").localeCompare(String(a.updated_at || a.created_at || ""));
    });
    if (meta) meta.textContent = active.length + " 条活跃 / 共 " + all.length + " 条";
    if (!active.length) {
      box.innerHTML = '<div class="tt-portal-hub-empty">当前没有待处理或待验收的跨文档批注。在任意文档划词即可新增。</div>';
      return;
    }
    box.innerHTML = active.map(function (a) {
      const st = String(a.status || "pending");
      const badgeCls = st === "claimed" ? "tt-portal-badge--claimed" : (st === "applied" ? "tt-portal-badge--applied" : "tt-portal-badge--pending");
      const docHref = "/docs/" + String(a.page_path || "").replace(/^\/+/, "");
      const quote = a.selected_text ? '<div class="tt-portal-hub-ann-quote">“' + esc(String(a.selected_text).slice(0, 140)) + "”</div>" : "";
      const actor = a.claimed_by ? '<span class="tt-portal-hub-pill">' + esc(a.claimed_by) + "</span>" : "";
      return (
        '<a class="tt-portal-hub-ann" href="' + esc(docHref) + '">' +
        '<div class="tt-portal-hub-ann-top">' +
        '<span class="tt-portal-badge ' + badgeCls + '"><span class="tt-portal-dot"></span>' + esc(ANN_STATUS_TEXT[st] || st) + "</span>" +
        '<span class="tt-portal-hub-id">' + esc(a.annotation_id) + "</span>" +
        '<span class="tt-portal-hub-doc-path">' + esc(a.page_path) + "</span>" + actor + "</div>" +
        quote +
        '<div class="tt-portal-hub-ann-comment">' + esc(a.comment) + "</div></a>"
      );
    }).join("");
  }

  async function refreshHub(hubCfg) {
    const syncEl = document.getElementById("tt-portal-hub-sync");
    try {
      const results = await Promise.all([
        fetch("/api/portal", { cache: "no-store" }).then(function (r) { return r.json(); }),
        fetch("/api/state", { cache: "no-store" }).then(function (r) { return r.json(); }),
        fetch("/api/annotations", { cache: "no-store" }).then(function (r) { return r.json(); })
      ]);
      renderHubTasks(hubCfg, results[1]);
      renderHubSections(hubCfg, results[0]);
      renderHubAnnotations(results[2]);
      if (syncEl) {
        const d = new Date();
        const pad = function (n) { return n < 10 ? "0" + n : String(n); };
        syncEl.textContent = "同步于 " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
      }
    } catch (_) {
      if (syncEl) syncEl.textContent = "同步失败";
    }
  }

  async function fetchPortal() {
    try {
      const res = await fetch("/api/portal", { cache: "no-store" });
      if (!res.ok) return null;
      return await res.json();
    } catch (_) {
      return null;
    }
  }

  async function init() {
    const data = await fetchPortal();
    if (!data || !data.enabled || !Array.isArray(data.tabs) || !data.tabs.length) return;
    state.portal = data;
    state.isCompactDefault = matchesCompact(data.compact_paths);
    if (state.isCompactDefault) {
      state.collapsed = true;
    } else {
      try { state.collapsed = sessionStorage.getItem(COLLAPSE_KEY) === "1"; } catch (_) { state.collapsed = false; }
    }
    bindGlobalEvents();
    renderNav();

    const hubEl = document.getElementById("tt-portal-hub-config");
    if (hubEl) {
      try {
        const hubCfg = JSON.parse(hubEl.textContent || "{}");
        refreshHub(hubCfg);
        const btn = document.getElementById("tt-portal-hub-refresh");
        if (btn) btn.addEventListener("click", function () { refreshHub(hubCfg); });
        window.setInterval(function () { refreshHub(hubCfg); }, HUB_POLL_MS);
      } catch (_) {}
    }

    window.setInterval(async function () {
      const next = await fetchPortal();
      if (!next || !next.enabled) return;
      state.portal = next;
      updateLiveBadges(next.annotation_counts);
    }, POLL_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
