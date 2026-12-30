# SPDX-License-Identifier: Apache-2.0
"""Pluggable portal navigation, extra doc mounts, zero-dependency Markdown renderer, and Hub pages."""
from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

from .annotations import (
    VALID_ANNOTATION_STATUSES,
    AnnotationStore,
    normalize_page_path,
    resolve_doc_path,
)
from .store import TreeStore

_MOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_HTML_CLOSE_RE = re.compile(r"</html\s*>", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})\s*([A-Za-z0-9_+.-]*)\s*$")
_HR_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_SAFE_HREF_RE = re.compile(r"^(https?://|mailto:|/|#|\./|\.\./)", re.IGNORECASE)


def parse_extra_docs_dirs(
    raw_specs: dict[str, Path | str] | Iterable[str] | None,
) -> dict[str, Path]:
    """Parse `--extra-docs-dir name=path` specs into validated resolved mount roots."""
    if not raw_specs:
        return {}
    mounts: dict[str, Path] = {}
    items = raw_specs.items() if isinstance(raw_specs, dict) else []
    if not isinstance(raw_specs, dict):
        parsed_pairs: list[tuple[str, str]] = []
        for spec in raw_specs:
            text = str(spec or "").strip()
            if not text:
                continue
            if "=" not in text:
                raise ValueError(f"Invalid --extra-docs-dir spec (expected name=path): {spec!r}")
            name, raw_path = text.split("=", 1)
            parsed_pairs.append((name.strip(), raw_path.strip()))
        items = parsed_pairs
    for name, raw_path in items:
        clean_name = str(name or "").strip()
        if not clean_name or clean_name in (".", "..") or not _MOUNT_NAME_RE.match(clean_name):
            raise ValueError(f"Invalid extra docs mount name: {clean_name!r}")
        if not str(raw_path or "").strip():
            raise ValueError(f"Empty path for extra docs mount {clean_name!r}")
        mounts[clean_name] = Path(raw_path).resolve()
    return mounts


def resolve_doc_target(
    docs_root: Path | None,
    extra_mounts: dict[str, Path] | None,
    rel_path: str,
) -> tuple[Path, str]:
    """Resolve a `/docs/...` or `/docs/_mount/<name>/...` path safely."""
    norm = normalize_page_path(rel_path)
    if norm == "_mount" or norm.startswith("_mount/"):
        mounts = extra_mounts or {}
        parts = norm.split("/")
        if len(parts) < 2 or not parts[1]:
            raise KeyError("Mount name required")
        mount_name = parts[1]
        if mount_name not in mounts:
            raise KeyError(f"Unknown extra docs mount: {mount_name}")
        sub_rel = "/".join(parts[2:])
        target = resolve_doc_path(mounts[mount_name], sub_rel)
        return target, norm
    if docs_root is None:
        raise KeyError("docs_dir is not configured")
    return resolve_doc_path(docs_root, norm), norm


def load_portal_config(
    config_path: Path | str | None,
    *,
    store: TreeStore | None = None,
) -> dict[str, Any]:
    """Load portal navigation JSON live from disk (supports hot-reload)."""
    if not config_path or not str(config_path).strip():
        return {"enabled": False, "tabs": []}
    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        return {"enabled": False, "tabs": []}
    try:
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"enabled": False, "tabs": []}
    if not isinstance(raw, dict):
        return {"enabled": False, "tabs": []}

    tabs = raw.get("tabs")
    if not isinstance(tabs, list):
        tabs = []
    compact_paths = raw.get("compact_paths")
    if not isinstance(compact_paths, list):
        compact_paths = []

    counts: dict[str, int] = {st: 0 for st in VALID_ANNOTATION_STATUSES}
    counts["total"] = 0
    if store is not None:
        try:
            anns = AnnotationStore(store).list()
            for a in anns:
                st = str(a.get("status") or "pending")
                if st in counts:
                    counts[st] += 1
            counts["total"] = len(anns)
        except Exception:
            pass

    return {
        "enabled": True,
        "brand": str(raw.get("brand") or "Workbench"),
        "compact_paths": [str(p) for p in compact_paths if str(p).strip()],
        "tabs": tabs,
        "annotation_counts": counts,
    }


def inject_portal_assets(html_text: str) -> str:
    """Inject portal navigation CSS/JS into an HTML response in memory."""
    if "/_tt/portal_nav.js" in html_text:
        return html_text
    snippet = (
        '\n<link rel="stylesheet" href="/_tt/portal_nav.css">\n'
        '<script src="/_tt/portal_nav.js" defer></script>\n'
    )
    matches = list(_BODY_CLOSE_RE.finditer(html_text))
    if matches:
        idx = matches[-1].start()
        return html_text[:idx] + snippet + html_text[idx:]
    html_matches = list(_HTML_CLOSE_RE.finditer(html_text))
    if html_matches:
        idx = html_matches[-1].start()
        return html_text[:idx] + snippet + html_text[idx:]
    return html_text + snippet


def _slugify_heading(text: str, seen: dict[str, int]) -> str:
    plain = re.sub(r"`([^`]*)`", r"\1", text)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    plain = re.sub(r"[*_~]+", "", plain).strip().lower()
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", plain).strip("-") or "section"
    n = seen.get(slug, 0) + 1
    seen[slug] = n
    return slug if n == 1 else f"{slug}-{n}"


def _sanitize_href(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return "#"
    if _SAFE_HREF_RE.match(u) or (":" not in u.split("/", 1)[0]):
        return html_lib.escape(u, quote=True)
    return "#"


def _render_inline(text: str) -> str:
    """Render inline Markdown (code, links, bold, italic, strikethrough) safely."""
    tokens: list[str] = []

    def _stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00TTTOK{idx}\x00"

    # 1. Inline code spans first so inner markdown is never mangled
    def _code_sub(m: re.Match[str]) -> str:
        return _stash(f"<code>{html_lib.escape(m.group(1))}</code>")

    work = re.sub(r"`([^`\n]+)`", _code_sub, text)
    work = html_lib.escape(work)

    # 2. Images ![alt](url) and Links [label](url)
    def _img_sub(m: re.Match[str]) -> str:
        alt = m.group(1)
        src = _sanitize_href(html_lib.unescape(m.group(2)))
        return _stash(f'<img src="{src}" alt="{alt}" loading="lazy">')

    def _link_sub(m: re.Match[str]) -> str:
        label = m.group(1)
        href = _sanitize_href(html_lib.unescape(m.group(2)))
        target = ' target="_blank" rel="noopener"' if href.startswith(("http://", "https://")) else ""
        return _stash(f'<a href="{href}"{target}>{label}</a>')

    work = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", _img_sub, work)
    work = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link_sub, work)

    # 3. Bold, strikethrough, italic
    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"__(.+?)__", r"<strong>\1</strong>", work)
    work = re.sub(r"~~(.+?)~~", r"<del>\1</del>", work)
    work = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<em>\1</em>", work)

    for idx, frag in enumerate(tokens):
        work = work.replace(f"\x00TTTOK{idx}\x00", frag)
    return work


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _parse_table_aligns(sep_line: str) -> list[str]:
    aligns: list[str] = []
    for cell in _split_table_row(sep_line):
        c = cell.strip()
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def markdown_to_html_body(md_text: str) -> tuple[str, str]:
    """Convert Markdown text into `(html_body, first_h1_title)` with zero external deps."""
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    seen_slugs: dict[str, int] = {}
    first_title = ""
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Fenced code block
        fm = _FENCE_RE.match(stripped)
        if fm:
            fence_char = fm.group(1)[0]
            fence_len = len(fm.group(1))
            lang = fm.group(2).strip()
            code_lines: list[str] = []
            i += 1
            while i < n:
                end_s = lines[i].strip()
                if end_s.startswith(fence_char * fence_len) and set(end_s) == {fence_char}:
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            lang_badge = f'<div class="tt-md-code-lang">{html_lib.escape(lang)}</div>' if lang else ""
            code_html = html_lib.escape("\n".join(code_lines))
            cls = f' class="language-{html_lib.escape(lang)}"' if lang else ""
            out.append(f'<div class="tt-md-code-wrap">{lang_badge}<pre><code{cls}>{code_html}</code></pre></div>')
            continue

        # ATX Heading
        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            raw_title = hm.group(2).strip()
            if lvl == 1 and not first_title:
                first_title = re.sub(r"[`*_~]+", "", raw_title).strip()
            slug = _slugify_heading(raw_title, seen_slugs)
            out.append(
                f'<h{lvl} id="{html_lib.escape(slug, quote=True)}">'
                f'{_render_inline(raw_title)}'
                f'<a class="tt-md-anchor" href="#{html_lib.escape(slug, quote=True)}" aria-label="Section link">#</a>'
                f"</h{lvl}>"
            )
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue

        # GFM Table
        if "|" in line and (i + 1) < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            aligns = _parse_table_aligns(lines[i + 1])
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_cells = []
            for idx, h in enumerate(headers):
                al = aligns[idx] if idx < len(aligns) else "left"
                th_cells.append(f'<th style="text-align:{al}">{_render_inline(h)}</th>')
            tr_rows = []
            for r in rows:
                tds = []
                for idx in range(max(len(headers), len(r))):
                    val = r[idx] if idx < len(r) else ""
                    al = aligns[idx] if idx < len(aligns) else "left"
                    tds.append(f'<td style="text-align:{al}">{_render_inline(val)}</td>')
                tr_rows.append("<tr>" + "".join(tds) + "</tr>")
            out.append(
                '<div class="tt-md-table-wrap"><table><thead><tr>'
                + "".join(th_cells)
                + "</tr></thead><tbody>"
                + "".join(tr_rows)
                + "</tbody></table></div>"
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            bq_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner_html, _ = markdown_to_html_body("\n".join(bq_lines))
            out.append(f"<blockquote>{inner_html}</blockquote>")
            continue

        # Lists (unordered or ordered)
        if _UL_RE.match(line) or _OL_RE.match(line):
            is_ol = bool(_OL_RE.match(line))
            tag = "ol" if is_ol else "ul"
            pat = _OL_RE if is_ol else _UL_RE
            items: list[str] = []
            while i < n:
                lm = pat.match(lines[i])
                if not lm:
                    break
                item_txt = lm.group(3).strip()
                if item_txt.startswith("[x] ") or item_txt.startswith("[X] "):
                    item_html = '<span class="tt-md-chk is-done" aria-label="checked">&#10003;</span> ' + _render_inline(item_txt[4:])
                elif item_txt.startswith("[ ] "):
                    item_html = '<span class="tt-md-chk" aria-label="unchecked"></span> ' + _render_inline(item_txt[4:])
                else:
                    item_html = _render_inline(item_txt)
                items.append(f"<li>{item_html}</li>")
                i += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue

        # Paragraph
        para_lines: list[str] = [stripped]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if (
                not nxt_s
                or _HEADING_RE.match(nxt)
                or _FENCE_RE.match(nxt_s)
                or _HR_RE.match(nxt)
                or nxt_s.startswith(">")
                or _UL_RE.match(nxt)
                or _OL_RE.match(nxt)
                or ("|" in nxt and (i + 1) < n and _TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            para_lines.append(nxt_s)
            i += 1
        out.append(f"<p>{_render_inline(' '.join(para_lines))}</p>")

    return "\n".join(out), first_title


_MD_CSS = """
:root{--m-bg:#f8fafc;--m-paper:#ffffff;--m-ink:#0f172a;--m-ink2:#334155;--m-muted:#64748b;--m-line:#e2e8f0;--m-soft:#f1f5f9;--m-accent:#1d4ed8;--m-sans:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI","PingFang SC","Hiragino Sans GB","Noto Sans SC",sans-serif;--m-mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Monaco,Consolas,monospace;}
*{box-sizing:border-box}
html{scroll-behavior:smooth;background:var(--m-bg);color:var(--m-ink)}
body{margin:0;font-family:var(--m-sans);font-size:15.5px;line-height:1.78;color:var(--m-ink);background:var(--m-bg);-webkit-font-smoothing:antialiased}
.tt-md-shell{max-width:920px;margin:24px auto 72px;padding:0 20px}
.tt-md-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:14px;padding:8px 14px;background:var(--m-paper);border:1px solid var(--m-line);border-radius:10px;font-size:12.5px;color:var(--m-muted)}
.tt-md-path{font-family:var(--m-mono);color:var(--m-ink2);overflow-wrap:anywhere}
.tt-md-actions{display:inline-flex;align-items:center;gap:8px;flex-shrink:0}
.tt-md-raw{display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border-radius:6px;border:1px solid var(--m-line);background:var(--m-bg);color:var(--m-ink2);text-decoration:none;font-size:12px;font-weight:550}
.tt-md-raw:hover{border-color:#94a3b8;color:var(--m-ink);background:var(--m-soft)}
.tt-md-article{background:var(--m-paper);border:1px solid var(--m-line);border-radius:12px;padding:34px 40px 44px;box-shadow:0 1px 3px rgba(15,23,42,.04)}
@media(max-width:680px){.tt-md-article{padding:22px 18px 28px}}
.tt-md-article h1,.tt-md-article h2,.tt-md-article h3,.tt-md-article h4{color:var(--m-ink);font-weight:700;letter-spacing:-0.015em;line-height:1.3;scroll-margin-top:64px}
.tt-md-article h1{font-size:27px;margin:0 0 18px;padding-bottom:12px;border-bottom:1px solid var(--m-line)}
.tt-md-article h2{font-size:20px;margin:34px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--m-soft)}
.tt-md-article h3{font-size:16.5px;margin:24px 0 8px}
.tt-md-article h4{font-size:15px;margin:18px 0 6px;color:var(--m-ink2)}
.tt-md-anchor{margin-left:8px;font-size:0.8em;color:#cbd5e1;text-decoration:none;font-weight:500;opacity:0;transition:opacity .15s}
.tt-md-article :is(h1,h2,h3,h4,h5,h6):hover .tt-md-anchor,.tt-md-anchor:focus{opacity:1;color:var(--m-accent)}
.tt-md-article p{margin:0 0 14px;color:var(--m-ink2)}
.tt-md-article a{color:var(--m-accent);text-underline-offset:3px}
.tt-md-article ul,.tt-md-article ol{margin:0 0 16px;padding-left:24px;color:var(--m-ink2)}
.tt-md-article li{margin:5px 0}
.tt-md-article hr{border:0;border-top:1px solid var(--m-line);margin:26px 0}
.tt-md-article blockquote{margin:16px 0;padding:10px 16px;background:var(--m-bg);border:1px solid var(--m-line);border-radius:8px;color:var(--m-ink2)}
.tt-md-article blockquote p:last-child{margin-bottom:0}
.tt-md-article code{font-family:var(--m-mono);font-size:0.87em;padding:1.5px 5px;border-radius:5px;background:var(--m-soft);color:#0f172a}
.tt-md-code-wrap{position:relative;margin:16px 0;border:1px solid #1e293b;border-radius:9px;overflow:hidden;background:#0f172a}
.tt-md-code-lang{padding:5px 12px;font-family:var(--m-mono);font-size:11px;color:#94a3b8;background:#1e293b;border-bottom:1px solid rgba(255,255,255,.06);text-transform:lowercase}
.tt-md-code-wrap pre{margin:0;padding:14px 16px;overflow-x:auto;font-family:var(--m-mono);font-size:13px;line-height:1.6;color:#e2e8f0}
.tt-md-code-wrap pre code{padding:0;background:transparent;color:inherit;font-size:inherit}
.tt-md-table-wrap{margin:16px 0;overflow-x:auto;border:1px solid var(--m-line);border-radius:9px}
.tt-md-article table{width:100%;border-collapse:collapse;font-size:13.5px;font-variant-numeric:tabular-nums}
.tt-md-article th{background:var(--m-bg);color:var(--m-ink);font-weight:650;padding:9px 12px;border-bottom:1px solid var(--m-line);white-space:nowrap}
.tt-md-article td{padding:8px 12px;border-bottom:1px solid var(--m-soft);color:var(--m-ink2);vertical-align:top}
.tt-md-article tr:last-child td{border-bottom:0}
.tt-md-article img{max-width:100%;height:auto;border-radius:8px;border:1px solid var(--m-line)}
.tt-md-chk{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;border:1.5px solid #94a3b8;border-radius:4px;font-size:10px;vertical-align:middle;margin-right:2px}
.tt-md-chk.is-done{background:#047857;border-color:#047857;color:#fff}
"""


def render_markdown_to_html(
    md_text: str,
    *,
    page_path: str = "",
    raw_url: str = "?raw=1",
) -> str:
    """Render Markdown into a clean standalone HTML page (ready for in-memory overlay injection)."""
    body_html, h1 = markdown_to_html_body(md_text)
    page_title = h1 or Path(page_path).name or "Document"
    safe_title = html_lib.escape(page_title)
    safe_path = html_lib.escape(page_path)
    safe_raw = html_lib.escape(raw_url, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        f"<style>{_MD_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="tt-md-shell">\n'
        '  <div class="tt-md-bar">\n'
        f'    <span class="tt-md-path">{safe_path}</span>\n'
        '    <div class="tt-md-actions">\n'
        f'      <a class="tt-md-raw" href="{safe_raw}">Raw Markdown</a>\n'
        "    </div>\n"
        "  </div>\n"
        f'  <article class="tt-md-article">\n{body_html}\n  </article>\n'
        "</div>\n"
        "</body>\n"
        "</html>\n"
    )


def render_hub_page(tab_cfg: dict[str, Any], portal_cfg: dict[str, Any]) -> str:
    """Render a generic Hub HTML shell for `/portal/<tab_id>` hydrated by portal_nav.js."""
    brand = str(portal_cfg.get("brand") or "Workbench")
    tab_label = str(tab_cfg.get("label") or tab_cfg.get("id") or "Hub")
    tab_desc = str(tab_cfg.get("description") or "")
    hub_payload = {
        "tab_id": str(tab_cfg.get("id") or ""),
        "label": tab_label,
        "description": tab_desc,
        "filter_tags": list(tab_cfg.get("filter_tags") or []),
        "sections": list(tab_cfg.get("sections") or []),
    }
    cfg_json = json.dumps(hub_payload, ensure_ascii=False).replace("</", "<\\/")
    safe_title = html_lib.escape(f"{tab_label} · {brand}")
    safe_heading = html_lib.escape(tab_label)
    safe_desc = html_lib.escape(tab_desc)
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        '<link rel="stylesheet" href="/_tt/portal_nav.css">\n'
        "</head>\n"
        '<body class="tt-portal-hub-body">\n'
        '<main class="tt-portal-hub" id="tt-portal-hub-app">\n'
        '  <header class="tt-portal-hub-head">\n'
        '    <div class="tt-portal-hub-head-text">\n'
        f'      <h1 class="tt-portal-hub-title">{safe_heading}</h1>\n'
        + (f'      <p class="tt-portal-hub-desc">{safe_desc}</p>\n' if safe_desc else "")
        + "    </div>\n"
        '    <div class="tt-portal-hub-actions">\n'
        '      <span class="tt-portal-hub-sync" id="tt-portal-hub-sync">实时同步</span>\n'
        '      <button type="button" class="tt-portal-hub-refresh" id="tt-portal-hub-refresh">刷新</button>\n'
        "    </div>\n"
        "  </header>\n"
        '  <section class="tt-portal-hub-block" aria-labelledby="tt-portal-hub-tasks-h">\n'
        '    <div class="tt-portal-hub-block-head">\n'
        '      <h2 id="tt-portal-hub-tasks-h">专题任务推进</h2>\n'
        '      <span class="tt-portal-hub-meta" id="tt-portal-hub-tasks-meta">加载中…</span>\n'
        "    </div>\n"
        '    <div id="tt-portal-hub-tasks" class="tt-portal-hub-tasks"></div>\n'
        "  </section>\n"
        '  <section class="tt-portal-hub-block" aria-labelledby="tt-portal-hub-docs-h">\n'
        '    <div class="tt-portal-hub-block-head">\n'
        '      <h2 id="tt-portal-hub-docs-h">专题文档与实证报告</h2>\n'
        '      <span class="tt-portal-hub-meta" id="tt-portal-hub-docs-meta"></span>\n'
        "    </div>\n"
        '    <div id="tt-portal-hub-sections" class="tt-portal-hub-sections"></div>\n'
        "  </section>\n"
        '  <section class="tt-portal-hub-block" aria-labelledby="tt-portal-hub-anns-h">\n'
        '    <div class="tt-portal-hub-block-head">\n'
        '      <h2 id="tt-portal-hub-anns-h">跨文档活跃批注队列</h2>\n'
        '      <span class="tt-portal-hub-meta" id="tt-portal-hub-anns-meta">加载中…</span>\n'
        "    </div>\n"
        '    <div id="tt-portal-hub-annotations" class="tt-portal-hub-anns"></div>\n'
        "  </section>\n"
        "</main>\n"
        f'<script id="tt-portal-hub-config" type="application/json">{cfg_json}</script>\n'
        '<script src="/_tt/portal_nav.js" defer></script>\n'
        "</body>\n"
        "</html>\n"
    )
