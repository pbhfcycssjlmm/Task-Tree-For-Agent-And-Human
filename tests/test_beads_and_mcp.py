# SPDX-License-Identifier: Apache-2.0
"""Tests for beads JSONL adapter, MCP JSON-RPC server, HTTP API, and static HTML export."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from task_tree.beads_adapter import export_beads_jsonl, import_beads_jsonl
from task_tree.engine import TaskTreeEngine
from task_tree.mcp_server import handle_rpc
from task_tree.server import compute_ui_version, export_static_html, make_handler
from task_tree.store import TreeStore


class TestBeadsMcpAndServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TreeStore(self.root)
        self.store.init("Demo Project", "Incremental test")
        self.eng = TaskTreeEngine(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_beads_jsonl_roundtrip(self) -> None:
        p = self.eng.add_node("Epic A", priority="P0", tags=["perf"])
        c1 = self.eng.add_node("Subtask 1", parent_id=p.id, priority="P1")
        c2 = self.eng.add_node("Subtask 2", parent_id=p.id, depends_on=[c1.id])
        self.eng.complete_node(c1.id, evidence="ok")

        out_jsonl = self.root / "issues.jsonl"
        cnt = export_beads_jsonl(self.store, out_jsonl)
        self.assertEqual(cnt, 3)

        store2 = TreeStore(self.root / "imported")
        store2.init("Imported")
        imp = import_beads_jsonl(store2, out_jsonl)
        self.assertEqual(imp, 3)
        doc2 = store2.load()
        self.assertEqual(doc2.nodes[c2.id].parent_id, p.id)
        self.assertEqual(doc2.nodes[c2.id].depends_on, [c1.id])
        self.assertEqual(doc2.nodes[c1.id].status, "done")

    def test_mcp_jsonrpc_tools(self) -> None:
        r_init = handle_rpc(self.store, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(r_init["result"]["serverInfo"]["name"], "task-tree-mcp")
        r_list = handle_rpc(self.store, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in r_list["result"]["tools"]}
        self.assertTrue({"tt_resume", "tt_push", "tt_pop", "tt_done"}.issubset(names))

        r_add = handle_rpc(self.store, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tt_add", "arguments": {"title": "MCP Task", "priority": "P0"}}})
        nid = json.loads(r_add["result"]["content"][0]["text"])["id"]
        handle_rpc(self.store, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "tt_push", "arguments": {"node_id": nid, "reason": "test"}}})
        r_res = handle_rpc(self.store, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "tt_resume", "arguments": {}}})
        self.assertIn("MCP Task", r_res["result"]["content"][0]["text"])

    def test_http_server_and_static_export(self) -> None:
        n1 = self.eng.add_node("Primary Track", priority="P0")
        n2 = self.eng.add_node("Finished History", parent_id=n1.id, priority="P1")
        self.eng.complete_node(n2.id, evidence="verified")
        self.eng.push_focus(n1.id, reason="start")
        snap = export_static_html(self.store, self.root / "snapshot.html")
        txt = snap.read_text(encoding="utf-8")
        self.assertIn("__TASKTREE_SNAPSHOT__", txt)
        self.assertNotIn('"ui_version"', txt)
        self.assertIn("Primary Track", txt)
        self.assertIn("Finished History", txt)
        self.assertIn('class="flt-btn active" data-st="active"', txt)
        self.assertIn('data-st="queued"', txt)
        self.assertIn('data-st="done"', txt)
        self.assertIn('data-st="all"', txt)
        self.assertIn("已完成归档", txt)
        self.assertIn("data-archive-toggle", txt)
        self.assertIn('id="telemetry-ribbon"', txt)
        self.assertIn('id="inspector-tabs"', txt)
        self.assertIn('data-tab="detail"', txt)
        self.assertIn('data-tab="inbox"', txt)
        self.assertIn('data-tab="telemetry"', txt)
        self.assertNotIn('<link rel="stylesheet" href="app.css">', txt)
        self.assertNotIn('<script src="app.js"></script>', txt)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                index_html = r.read().decode("utf-8")
            self.assertIn('class="flt-btn active" data-st="active"', index_html)
            self.assertIn('id="ribbon-exts"', index_html)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/app.js", timeout=5) as r:
                app_js = r.read().decode("utf-8")
            self.assertIn("isPureDoneSubtree", app_js)
            self.assertIn("FILTER_STORAGE_KEY", app_js)
            self.assertIn("switchTab", app_js)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tree", timeout=5) as r:
                data = json.loads(r.read().decode())
            self.assertEqual(data["tree"]["active_node_id"], n1.id)
            self.assertIn("ui_version", data)
            self.assertEqual(len(data["ui_version"]), 12)
            self.assertEqual(data["ui_version"], compute_ui_version())
            self.assertIn("checkUiVersion", app_js)
            self.assertIn('id="ui-update-bar"', index_html)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/inbox",
                data=json.dumps({"node_id": n1.id, "text": "Check MME next", "action": "comment"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                res = json.loads(r.read().decode())
            self.assertTrue(res["ok"])
            self.assertEqual(len(self.store.load().human_inbox), 1)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
