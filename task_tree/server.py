# SPDX-License-Identifier: Apache-2.0
"""Zero-dependency stdlib HTTP server + single-file static HTML exporter."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .engine import TaskTreeEngine
from .store import TreeStore

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
_UI_ASSET_FILES = ("index.html", "app.css", "app.js")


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
) -> type[BaseHTTPRequestHandler]:
    last_sync_mtime: list[float] = [-1.0]
    last_sync_at: list[float] = [0.0]
    sync_lock = threading.Lock()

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

        def _send_file(self, path: Path, ctype: str) -> None:
            raw = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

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
            if parsed.path == "/api/tree":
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
                if parsed.path == "/api/inbox":
                    note = eng.add_human_note(
                        str(body.get("node_id", "")),
                        str(body.get("text", "")),
                        author=str(body.get("author") or "human"),
                        action=str(body.get("action") or "comment"),
                    )
                    return self._send_json({"ok": True, "note_id": note.note_id})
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
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)

    return Handler


def run_server(store: TreeStore, host: str = "127.0.0.1", port: int = 8787, *, sync_cmd: str = "") -> None:
    srv = ThreadingHTTPServer((host, port), make_handler(store, sync_cmd=sync_cmd))
    print(f"Task-Tree Human Live UI serving {store.tree_path} at http://{host}:{port}/", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
