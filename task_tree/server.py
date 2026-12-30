# SPDX-License-Identifier: Apache-2.0
"""Zero-dependency stdlib HTTP server + single-file static HTML exporter."""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import mimetypes
import os
import re
import subprocess
import threading
import time
import urllib.parse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agents import (
    AgentEventStore,
    AgentStore,
    discover_antigravity_conversations,
    resolve_doc_route,
    resolve_node_route,
)
from .annotations import (
    AnnotationStore,
    compute_doc_version,
)
from .engine import TaskTreeEngine
from .portal import (
    inject_portal_assets,
    load_portal_config,
    parse_extra_docs_dirs,
    render_hub_page,
    render_markdown_to_html,
    resolve_doc_target,
)
from .store import TreeStore

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
_UI_ASSET_FILES = ("index.html", "app.css", "app.js")
_ANN_ACTION_RE = re.compile(r"^/api/annotations/([^/]+)/(claim|apply|resolve)$")
_AGENT_ACTION_RE = re.compile(r"^/api/agents/([^/]+)/(bind|heartbeat|delete)$")
_AGENT_EVENT_ACTION_RE = re.compile(r"^/api/agent-events/([^/]+)/(claim|done)$")
_INBOX_CLAIM_RE = re.compile(r"^/api/inbox/([^/]+)/claim$")
_PORTAL_TAB_RE = re.compile(r"^/portal/([^/]+)/?$")
_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_HTML_CLOSE_RE = re.compile(r"</html\s*>", re.IGNORECASE)


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    explicit = {
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
    }
    if ext in explicit:
        return explicit[ext]
    ctype, _ = mimetypes.guess_type(str(path))
    return ctype or "application/octet-stream"


def inject_annotator_overlay(
    html_text: str,
    *,
    page_path: str,
    default_target_node: str = "",
    default_target_conv: str = "",
) -> bytes:
    """Inject annotation overlay assets in memory before </body> (never writes to disk)."""
    cfg = {
        "page_path": page_path,
        "api_base": "",
        "default_target_node": default_target_node,
        "default_target_conv": default_target_conv,
        "poll_interval_ms": 1500,
    }
    cfg_json = json.dumps(cfg, ensure_ascii=False).replace("</", "<\\/")
    snippet = (
        f'\n<script id="tt-annotator-config" type="application/json">{cfg_json}</script>\n'
        '<link rel="stylesheet" href="/_tt/doc_annotator.css">\n'
        '<script src="/_tt/doc_annotator.js" defer></script>\n'
    )
    matches = list(_BODY_CLOSE_RE.finditer(html_text))
    if matches:
        idx = matches[-1].start()
        return (html_text[:idx] + snippet + html_text[idx:]).encode("utf-8")
    html_matches = list(_HTML_CLOSE_RE.finditer(html_text))
    if html_matches:
        idx = html_matches[-1].start()
        return (html_text[:idx] + snippet + html_text[idx:]).encode("utf-8")
    return (html_text + snippet).encode("utf-8")


def _render_docs_dir_index(dir_path: Path, rel_dir: str) -> bytes:
    title = f"/docs/{rel_dir}" if rel_dir else "/docs/"
    entries: list[str] = []
    if rel_dir:
        entries.append('<li><a href="../">../</a></li>')
    for child in sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if child.name.startswith("."):
            continue
        suffix = "/" if child.is_dir() else ""
        href = urllib.parse.quote(child.name) + suffix
        label = html_lib.escape(child.name + suffix)
        entries.append(f'<li><a href="{href}">{label}</a></li>')
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{html_lib.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;color:#0f172a}"
        "h1{font-size:18px;font-weight:650}ul{list-style:none;padding:0}li{padding:6px 0;border-bottom:1px solid #e2e8f0}"
        "a{color:#1d4ed8;text-decoration:none}a:hover{text-decoration:underline}</style></head><body>"
        f"<h1>{html_lib.escape(title)}</h1><ul>{''.join(entries)}</ul></body></html>"
    )
    return body.encode("utf-8")


def compute_ui_version(ui_dir: Path = UI_DIR) -> str:
    """Compute a lightweight 12-hex-char fingerprint of frontend UI assets."""
    h = hashlib.sha256()
    for name in _UI_ASSET_FILES:
        p = ui_dir / name
        if p.is_file():
            h.update(name.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()[:12]


def build_ui_payload(store: TreeStore, *, include_ui_version: bool = True) -> dict[str, Any]:
    eng = TaskTreeEngine(store)
    doc = store.load()
    d = doc.to_dict()
    rollups = {nid: eng.rollup_progress(doc, nid) for nid in doc.nodes}
    payload: dict[str, Any] = {
        "mode": "live",
        "tree": d,
        "rollups": rollups,
        "resume": eng.build_resume_packet(),
        "events": store.recent_events(40),
    }
    if include_ui_version:
        payload["ui_version"] = compute_ui_version()
    return payload


def export_static_html(store: TreeStore, output_path: Path | str) -> Path:
    """Export a single self-contained HTML snapshot (zero server, works via file:// or GitHub Pages)."""
    payload = build_ui_payload(store, include_ui_version=False)
    payload["mode"] = "static"
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    css = (UI_DIR / "app.css").read_text(encoding="utf-8")
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    data_blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = html.replace('<link rel="stylesheet" href="/_tt/portal_nav.css">\n', "")
    html = html.replace('<script src="/_tt/portal_nav.js" defer></script>\n', "")
    html = html.replace('<link rel="stylesheet" href="app.css">', f"<style>\n{css}\n</style>")
    html = html.replace(
        '<script src="app.js"></script>',
        f"<script>window.__TASKTREE_SNAPSHOT__ = {data_blob};</script>\n<script>\n{js}\n</script>",
    )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


def make_handler(
    store: TreeStore,
    *,
    sync_cmd: str = "",
    sync_interval_sec: float = 15.0,
    docs_dir: Path | str | None = None,
    extra_docs_dirs: dict[str, Path | str] | list[str] | None = None,
    portal_config: Path | str | None = None,
    default_target_node: str = "",
    default_target_conv: str = "",
) -> type[BaseHTTPRequestHandler]:
    last_sync_mtime: list[float] = [-1.0]
    last_sync_at: list[float] = [0.0]
    sync_lock = threading.Lock()
    docs_root = Path(docs_dir).resolve() if docs_dir and str(docs_dir).strip() else None
    extra_mounts = parse_extra_docs_dirs(extra_docs_dirs)
    portal_cfg_path = Path(portal_config).resolve() if portal_config and str(portal_config).strip() else None
    ann_store = AnnotationStore(store)
    agent_store = AgentStore(store)
    event_store = AgentEventStore(store)

    def _maybe_sync() -> None:
        cmd = sync_cmd.strip()
        if not cmd or not store.exists():
            return
        with sync_lock:
            try:
                mt = store.tree_path.stat().st_mtime
                now = time.monotonic()
                if mt == last_sync_mtime[0] and (now - last_sync_at[0]) < sync_interval_sec:
                    return
                env = dict(os.environ)
                env["TASKTREE_IN_POST_SAVE"] = "1"
                subprocess.run(cmd, shell=True, env=env, capture_output=True, text=True, timeout=3)
                last_sync_mtime[0] = store.tree_path.stat().st_mtime
                last_sync_at[0] = time.monotonic()
            except Exception:
                pass

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return  # keep terminal clean

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, raw: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, path: Path, ctype: str) -> None:
            self._send_bytes(path.read_bytes(), ctype, status=200)

        def _send_redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _inject_doc_html(self, html_txt: str, page_path: str) -> bytes:
            out_txt = inject_portal_assets(html_txt) if portal_cfg_path is not None else html_txt
            return inject_annotator_overlay(
                out_txt,
                page_path=page_path,
                default_target_node=default_target_node,
                default_target_conv=default_target_conv,
            )

        def _serve_docs(self, parsed: urllib.parse.ParseResult) -> None:
            if docs_root is None and not extra_mounts:
                return self.send_error(HTTPStatus.NOT_FOUND)
            if parsed.path == "/docs":
                return self._send_redirect("/docs/")
            raw_rel = urllib.parse.unquote(parsed.path[len("/docs/"):])
            try:
                target, norm_rel = resolve_doc_target(docs_root, extra_mounts, raw_rel)
            except KeyError:
                return self.send_error(HTTPStatus.NOT_FOUND)
            except (PermissionError, ValueError) as exc:
                return self._send_json({"ok": False, "error": str(exc)}, status=403)
            if target.is_dir():
                if norm_rel and not parsed.path.endswith("/"):
                    return self._send_redirect(parsed.path + "/")
                index_file = target / "index.html"
                if index_file.is_file():
                    page_rel = f"{norm_rel}/index.html" if norm_rel else "index.html"
                    html_txt = index_file.read_text(encoding="utf-8", errors="replace")
                    return self._send_bytes(self._inject_doc_html(html_txt, page_rel), "text/html; charset=utf-8")
                dir_html = _render_docs_dir_index(target, norm_rel).decode("utf-8")
                if portal_cfg_path is not None:
                    dir_html = inject_portal_assets(dir_html)
                return self._send_bytes(dir_html.encode("utf-8"), "text/html; charset=utf-8")
            if not target.is_file():
                return self.send_error(HTTPStatus.NOT_FOUND)
            suffix = target.suffix.lower()
            if suffix in (".html", ".htm"):
                html_txt = target.read_text(encoding="utf-8", errors="replace")
                return self._send_bytes(self._inject_doc_html(html_txt, norm_rel), "text/html; charset=utf-8")
            if suffix == ".md":
                qs = urllib.parse.parse_qs(parsed.query)
                if (qs.get("raw") or [""])[0] == "1":
                    return self._send_file(target, "text/markdown; charset=utf-8")
                md_txt = target.read_text(encoding="utf-8", errors="replace")
                html_txt = render_markdown_to_html(md_txt, page_path=norm_rel, raw_url="?raw=1")
                return self._send_bytes(self._inject_doc_html(html_txt, norm_rel), "text/html; charset=utf-8")
            return self._send_file(target, _guess_mime(target))

        def _serve_portal_tab(self, tab_id: str) -> None:
            portal_cfg = load_portal_config(portal_cfg_path, store=store)
            if not portal_cfg.get("enabled"):
                return self.send_error(HTTPStatus.NOT_FOUND)
            tab_cfg = next(
                (t for t in portal_cfg.get("tabs", []) if isinstance(t, dict) and str(t.get("id") or "") == tab_id),
                None,
            )
            if tab_cfg is None or str(tab_cfg.get("kind") or "") != "hub":
                return self.send_error(HTTPStatus.NOT_FOUND)
            html_txt = render_hub_page(tab_cfg, portal_cfg)
            return self._send_bytes(html_txt.encode("utf-8"), "text/html; charset=utf-8")

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                return self._send_file(UI_DIR / "index.html", "text/html; charset=utf-8")
            if parsed.path == "/app.css":
                return self._send_file(UI_DIR / "app.css", "text/css; charset=utf-8")
            if parsed.path == "/app.js":
                return self._send_file(UI_DIR / "app.js", "application/javascript; charset=utf-8")
            if parsed.path == "/_tt/doc_annotator.css":
                return self._send_file(UI_DIR / "doc_annotator.css", "text/css; charset=utf-8")
            if parsed.path == "/_tt/doc_annotator.js":
                return self._send_file(UI_DIR / "doc_annotator.js", "application/javascript; charset=utf-8")
            if parsed.path == "/_tt/portal_nav.css":
                return self._send_file(UI_DIR / "portal_nav.css", "text/css; charset=utf-8")
            if parsed.path == "/_tt/portal_nav.js":
                return self._send_file(UI_DIR / "portal_nav.js", "application/javascript; charset=utf-8")
            if parsed.path == "/api/portal":
                return self._send_json(load_portal_config(portal_cfg_path, store=store))
            pm = _PORTAL_TAB_RE.match(parsed.path)
            if pm:
                return self._serve_portal_tab(urllib.parse.unquote(pm.group(1)))
            if parsed.path == "/docs" or parsed.path.startswith("/docs/"):
                return self._serve_docs(parsed)
            if parsed.path == "/api/annotations":
                qs = urllib.parse.parse_qs(parsed.query)
                page_path = (qs.get("path") or qs.get("page_path") or [None])[0]
                status_f = (qs.get("status") or [None])[0]
                node_f = (qs.get("target_node_id") or [None])[0]
                conv_f = (qs.get("target_conversation_id") or [None])[0]
                agent_f = (qs.get("target_agent_id") or [None])[0]
                try:
                    items = ann_store.list(
                        page_path=page_path,
                        status=status_f,
                        target_node_id=node_f,
                        target_conversation_id=conv_f,
                        target_agent_id=agent_f,
                    )
                    return self._send_json({"ok": True, "annotations": items})
                except PermissionError as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, status=403)
                except ValueError as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, status=400)
            if parsed.path == "/api/agents":
                qs = urllib.parse.parse_qs(parsed.query)
                managed_only = (qs.get("managed_only") or [""])[0].lower() in ("1", "true", "yes")
                agents = agent_store.list(managed_only=managed_only)
                return self._send_json({"ok": True, "agents": agents, "counts": agent_store.summary()})
            if parsed.path == "/api/agents/route":
                qs = urllib.parse.parse_qs(parsed.query)
                page_path = str((qs.get("page_path") or qs.get("path") or [""])[0] or "").strip()
                node_id = str((qs.get("node_id") or [""])[0] or "").strip()
                doc_route = resolve_doc_route(store, page_path) if page_path else None
                node_route = None
                if node_id:
                    nodes_map = store.load().nodes if store.exists() else {}
                    node_route = resolve_node_route(store, node_id, nodes_map)
                if doc_route is not None and (doc_route.get("agent_id") or node_route is None):
                    primary = doc_route
                elif node_route is not None:
                    primary = node_route
                else:
                    primary = resolve_doc_route(store, "")
                return self._send_json(
                    {"ok": True, "route": primary, "doc_route": doc_route, "node_route": node_route}
                )
            if parsed.path == "/api/agent-events":
                qs = urllib.parse.parse_qs(parsed.query)
                events = event_store.list(
                    to_agent=(qs.get("to_agent") or [None])[0],
                    from_agent=(qs.get("from_agent") or [None])[0],
                    status=(qs.get("status") or [None])[0],
                    node_id=(qs.get("node_id") or [None])[0],
                    kind=(qs.get("kind") or [None])[0],
                )
                raw_lim = (qs.get("limit") or [""])[0].strip()
                if raw_lim.isdigit() and int(raw_lim) > 0:
                    events = events[-int(raw_lim):]
                return self._send_json({"ok": True, "events": events})
            if parsed.path == "/api/docs/version":
                qs = urllib.parse.parse_qs(parsed.query)
                rel_path = (qs.get("path") or [""])[0]
                if not str(rel_path).strip():
                    return self._send_json({"ok": False, "error": "Missing query parameter: path"}, status=400)
                try:
                    ver = compute_doc_version(docs_root, rel_path, store, extra_docs_dirs=extra_mounts)
                    return self._send_json({"ok": True, **ver})
                except PermissionError as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, status=403)
                except ValueError as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, status=400)
            if parsed.path in ("/api/tree", "/api/state"):
                try:
                    _maybe_sync()
                    return self._send_json(build_ui_payload(store))
                except Exception as exc:
                    return self._send_json({"error": str(exc)}, status=500)
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            eng = TaskTreeEngine(store)
            try:
                body = self._read_json()
                if parsed.path == "/api/annotations":
                    req_page = str(body.get("page_path", ""))
                    req_agent_id = str(body.get("target_agent_id") or "").strip()
                    req_agent_name = str(body.get("target_agent_name") or "").strip()
                    req_conv = str(body.get("target_conversation_id") or "").strip()
                    if req_agent_id:
                        ag = agent_store.get(req_agent_id)
                        if ag:
                            if not req_agent_name:
                                req_agent_name = str(ag.get("display_name") or req_agent_id)
                            if not req_conv:
                                req_conv = str(ag.get("conversation_id") or "")
                    else:
                        route = resolve_doc_route(store, req_page)
                        if route.get("agent_id"):
                            req_agent_id = str(route["agent_id"])
                            req_agent_name = str(route.get("display_name") or req_agent_id)
                            if not req_conv:
                                req_conv = str(route.get("conversation_id") or "")
                    if not req_conv:
                        req_conv = default_target_conv
                    ann = ann_store.create(
                        page_path=req_page,
                        comment=str(body.get("comment", "")),
                        selected_text=str(body.get("selected_text", "")),
                        context_before=str(body.get("context_before", "")),
                        context_after=str(body.get("context_after", "")),
                        heading_anchor=str(body.get("heading_anchor", "")),
                        author=str(body.get("author") or "human"),
                        target_node_id=str(body.get("target_node_id") or default_target_node),
                        target_conversation_id=req_conv,
                        target_agent_id=req_agent_id,
                        target_agent_name=req_agent_name,
                    )
                    return self._send_json({"ok": True, "annotation": ann})
                m = _ANN_ACTION_RE.match(parsed.path)
                if m:
                    aid = urllib.parse.unquote(m.group(1))
                    action = m.group(2)
                    if action == "claim":
                        ann = ann_store.claim(aid, claimed_by=str(body.get("claimed_by") or "agent"))
                    elif action == "apply":
                        ann = ann_store.apply(
                            aid,
                            summary=str(body.get("summary") or body.get("applied_summary") or ""),
                            applied_by=str(body.get("applied_by") or ""),
                            file_sha=str(body.get("file_sha") or ""),
                            docs_dir=docs_root,
                            extra_docs_dirs=extra_mounts,
                        )
                    else:
                        ann = ann_store.resolve(aid)
                    return self._send_json({"ok": True, "annotation": ann})
                if parsed.path == "/api/agents":
                    ag = agent_store.upsert(
                        str(body.get("agent_id", "")),
                        display_name=str(body.get("display_name") or ""),
                        kind=str(body.get("kind") or "standalone"),
                        runtime=str(body.get("runtime") or "other"),
                        conversation_id=str(body.get("conversation_id") or ""),
                        parent_conversation_id=str(body.get("parent_conversation_id") or ""),
                        project_id=str(body.get("project_id") or ""),
                        role=str(body.get("role") or ""),
                        model=str(body.get("model") or ""),
                        owned_nodes=body.get("owned_nodes"),
                        owned_doc_prefixes=body.get("owned_doc_prefixes"),
                        is_default_coordinator=bool(body.get("is_default_coordinator", False)),
                        capabilities=body.get("capabilities"),
                        managed=bool(body.get("managed", True)),
                        status=str(body.get("status") or ""),
                        run_state=str(body.get("run_state") or ""),
                        watcher_pid=body.get("watcher_pid"),
                    )
                    return self._send_json({"ok": True, "agent": ag})
                if parsed.path == "/api/agents/discover":
                    res = discover_antigravity_conversations(
                        store,
                        project_id=body.get("project_id"),
                        all_projects=bool(body.get("all_projects", False)),
                    )
                    return self._send_json(res)
                am = _AGENT_ACTION_RE.match(parsed.path)
                if am:
                    ag_id = urllib.parse.unquote(am.group(1))
                    action = am.group(2)
                    if action == "bind":
                        bind_keys = (
                            "owned_nodes", "owned_doc_prefixes", "managed", "is_default_coordinator",
                            "display_name", "role", "model", "status", "kind", "runtime",
                            "conversation_id", "capabilities",
                        )
                        kwargs = {k: body[k] for k in bind_keys if k in body}
                        ag = agent_store.bind(ag_id, **kwargs)
                        return self._send_json({"ok": True, "agent": ag})
                    if action == "heartbeat":
                        ag = agent_store.heartbeat(
                            ag_id,
                            watcher_pid=body.get("watcher_pid"),
                            status=body.get("status"),
                            run_state=body.get("run_state"),
                        )
                        return self._send_json({"ok": True, "agent": ag})
                    deleted = agent_store.delete(ag_id)
                    return self._send_json({"ok": True, "deleted": deleted})
                if parsed.path == "/api/agent-events":
                    ev = event_store.dispatch(
                        to_agent=str(body.get("to_agent", "")),
                        message=str(body.get("message", "")),
                        from_agent=str(body.get("from_agent") or ""),
                        to_conversation_id=str(body.get("to_conversation_id") or ""),
                        node_id=str(body.get("node_id") or ""),
                        kind=str(body.get("kind") or "request"),
                        payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
                    )
                    return self._send_json({"ok": True, "event": ev})
                em = _AGENT_EVENT_ACTION_RE.match(parsed.path)
                if em:
                    eid = urllib.parse.unquote(em.group(1))
                    action = em.group(2)
                    if action == "claim":
                        ev = event_store.claim(eid, claimed_by=str(body.get("claimed_by") or ""))
                    else:
                        ev = event_store.done(
                            eid,
                            status=str(body.get("status") or "done"),
                            result=str(body.get("result") or ""),
                        )
                    return self._send_json({"ok": True, "event": ev})
                if parsed.path == "/api/inbox":
                    note = eng.add_human_note(
                        str(body.get("node_id", "")),
                        str(body.get("text", "")),
                        author=str(body.get("author") or "human"),
                        action=str(body.get("action") or "comment"),
                        target_agent_id=str(body.get("target_agent_id") or ""),
                        target_agent_name=str(body.get("target_agent_name") or ""),
                    )
                    return self._send_json(
                        {
                            "ok": True,
                            "note_id": note.note_id,
                            "target_agent_id": note.target_agent_id,
                            "target_agent_name": note.target_agent_name,
                        }
                    )
                im = _INBOX_CLAIM_RE.match(parsed.path)
                if im:
                    nid = urllib.parse.unquote(im.group(1))
                    note = eng.claim_inbox_note_for_agent(
                        nid, str(body.get("agent_id") or body.get("claimed_by") or "")
                    )
                    return self._send_json({"ok": True, "note": asdict(note)})
                if parsed.path == "/api/inbox/ack":
                    note = eng.ack_human_note(str(body["note_id"]))
                    return self._send_json({"ok": True, "note_id": note.note_id})
                if parsed.path == "/api/node/priority":
                    node = eng.update_node(str(body["node_id"]), priority=str(body["priority"]))
                    return self._send_json({"ok": True, "node_id": node.id, "priority": node.priority})
                if parsed.path == "/api/focus/push":
                    node = eng.push_focus(
                        str(body["node_id"]),
                        reason=str(body.get("reason") or "human focus switch"),
                        checkpoint_summary=str(body.get("checkpoint_summary") or ""),
                        checkpoint_next=str(body.get("checkpoint_next") or ""),
                    )
                    return self._send_json({"ok": True, "active_node_id": node.id})
                if parsed.path == "/api/focus/pop":
                    restored = eng.pop_focus(note=str(body.get("note") or "human pop"))
                    return self._send_json({"ok": True, "restored": restored})
                self.send_error(HTTPStatus.NOT_FOUND)
            except KeyError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            except PermissionError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=403)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)

    return Handler


def run_server(
    store: TreeStore,
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    sync_cmd: str = "",
    docs_dir: Path | str | None = None,
    extra_docs_dirs: dict[str, Path | str] | list[str] | None = None,
    portal_config: Path | str | None = None,
    default_target_node: str = "",
    default_target_conv: str = "",
) -> None:
    srv = ThreadingHTTPServer(
        (host, port),
        make_handler(
            store,
            sync_cmd=sync_cmd,
            docs_dir=docs_dir,
            extra_docs_dirs=extra_docs_dirs,
            portal_config=portal_config,
            default_target_node=default_target_node,
            default_target_conv=default_target_conv,
        ),
    )
    msg = f"Task-Tree Human Live UI serving {store.tree_path} at http://{host}:{port}/"
    if docs_dir and str(docs_dir).strip():
        msg += f" (docs: http://{host}:{port}/docs/ -> {Path(docs_dir).resolve()})"
    if portal_config and str(portal_config).strip():
        msg += f" (portal: {Path(portal_config).resolve()})"
    print(msg, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
