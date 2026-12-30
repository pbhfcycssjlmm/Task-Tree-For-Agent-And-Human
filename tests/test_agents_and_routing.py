# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit tests for Agent registry, routing, event bus, listener & discovery."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from task_tree.agent_listener import listen_for_agent
from task_tree.agents import (
    AgentEventStore,
    AgentStore,
    discover_antigravity_conversations,
    normalize_doc_prefix,
    resolve_doc_route,
    resolve_node_route,
)
from task_tree.engine import TaskTreeEngine
from task_tree.server import make_handler
from task_tree.store import TreeStore, add_inbox_note, claim_inbox_note_for_agent

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


class TestAgentRegistryAndRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.root.mkdir()
        self.store = TreeStore(self.root)
        self.store.init("Agent Mesh Test")
        self.eng = TaskTreeEngine(self.store)
        self.t_root = self.eng.add_node("Root Milestone", node_id="T-1")
        self.t_docs = self.eng.add_node("Editorial Track", parent_id="T-1", node_id="T-10")
        self.t_leaf = self.eng.add_node("Polish Intro", parent_id="T-10", node_id="T-11")
        self.t_other = self.eng.add_node("Other Track", parent_id="T-1", node_id="T-20")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_agent_crud_and_watcher_liveness(self) -> None:
        ag_store = AgentStore(self.store)
        coord = ag_store.upsert(
            "coord",
            display_name="Main Coordinator",
            kind="coordinator",
            runtime="antigravity",
            conversation_id="conv-coord",
            is_default_coordinator=True,
            watcher_pid=os.getpid(),
        )
        self.assertTrue(coord["watcher_alive"])
        self.assertTrue(coord["is_default_coordinator"])
        self.assertEqual(coord["status"], "online")

        # Dead PID reports watcher_alive=False
        ed = ag_store.upsert(
            "editor",
            display_name="Docs Editor",
            kind="standalone",
            runtime="antigravity",
            conversation_id="conv-editor",
            owned_doc_prefixes=["/series/", "series/deep/"],
            owned_nodes=["T-10"],
            watcher_pid=99999999,
        )
        self.assertEqual(ed["owned_doc_prefixes"], ["series/", "series/deep/"])
        self.assertFalse(ed["watcher_alive"])

        # Bind updates fields selectively and clears previous default coordinator when promoted
        bound = ag_store.bind("editor", role="editorial", model="gemini-neon", is_default_coordinator=True)
        self.assertEqual(bound["role"], "editorial")
        self.assertTrue(bound["is_default_coordinator"])
        self.assertFalse(ag_store.get("coord")["is_default_coordinator"])

        # Heartbeat updates watcher_pid and flips watcher_alive to True
        hb = ag_store.heartbeat("editor", watcher_pid=os.getpid(), run_state="RUN_STATE_IDLE")
        self.assertTrue(hb["watcher_alive"])
        self.assertEqual(hb["run_state"], "RUN_STATE_IDLE")
        self.assertTrue(hb["watcher_heartbeat_at"])

        # Delete removes agent cleanly
        deleted = ag_store.delete("editor")
        self.assertEqual(deleted["agent_id"], "editor")
        self.assertIsNone(ag_store.get("editor"))
        with self.assertRaises(KeyError):
            ag_store.delete("editor")

    def test_register_merges_discovered_placeholder_and_sync_avoids_duplicates(self) -> None:
        ag_store = AgentStore(self.store)
        # Step 1: Discovery creates an unmanaged placeholder for conv-shared-01
        ag_store.sync_discovered_agents(
            [
                {
                    "conversation_id": "conv-shared-01",
                    "display_name": "Discovered Draft Window",
                    "project_id": "proj-alpha",
                    "parent_conversation_id": "conv-parent-00",
                    "run_state": "RUN_STATE_RUNNING",
                }
            ]
        )
        before = ag_store.list()
        self.assertEqual(len(before), 1)
        self.assertFalse(before[0]["managed"])
        self.assertTrue(before[0]["agent_id"].startswith("ag-"))

        # Step 2: Registering managed=True with same conversation_id merges & cleans placeholder
        reg = ag_store.upsert(
            "series-editor",
            display_name="Series Editorial Agent",
            kind="standalone",
            runtime="antigravity",
            conversation_id="conv-shared-01",
            owned_doc_prefixes=["series/"],
            managed=True,
        )
        self.assertTrue(reg["managed"])
        self.assertEqual(reg["agent_id"], "series-editor")
        self.assertEqual(reg["run_state"], "RUN_STATE_RUNNING")
        self.assertEqual(reg["project_id"], "proj-alpha")
        self.assertEqual(reg["parent_conversation_id"], "conv-parent-00")
        after = ag_store.list()
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["agent_id"], "series-editor")

        # Step 3: Subsequent discovery sync matches managed record by conversation_id with zero duplicates
        sync_res = ag_store.sync_discovered_agents(
            [
                {
                    "conversation_id": "conv-shared-01",
                    "display_name": "Series Editorial Live",
                    "project_id": "proj-alpha",
                    "run_state": "RUN_STATE_IDLE",
                }
            ]
        )
        self.assertEqual(sync_res["created"], [])
        self.assertEqual(sync_res["updated"], ["series-editor"])
        final_agents = ag_store.list()
        self.assertEqual(len(final_agents), 1)
        self.assertTrue(final_agents[0]["managed"])
        self.assertEqual(final_agents[0]["run_state"], "RUN_STATE_IDLE")
        self.assertEqual(final_agents[0]["owned_doc_prefixes"], ["series/"])

    def test_longest_doc_prefix_and_ancestor_node_routing_with_fallback(self) -> None:
        ag_store = AgentStore(self.store)
        ag_store.upsert(
            "coord",
            display_name="Coordinator",
            kind="coordinator",
            conversation_id="conv-coord",
            is_default_coordinator=True,
        )
        ag_store.upsert(
            "series-ed",
            display_name="Series Editor",
            conversation_id="conv-series",
            owned_doc_prefixes=["/series/"],
            owned_nodes=["T-10"],
        )
        ag_store.upsert(
            "arch-ed",
            display_name="Arch Specialist",
            conversation_id="conv-arch",
            owned_doc_prefixes=["/series/arch/"],
        )
        # Discovered (unmanaged) agent must NEVER intercept routes
        ag_store.upsert(
            "unmanaged-ed",
            display_name="Unmanaged",
            conversation_id="conv-unmanaged",
            owned_doc_prefixes=["series/arch/spec.html"],
            owned_nodes=["T-11"],
            managed=False,
        )

        # Longest prefix match beats shorter prefix; unmanaged is ignored
        r1 = resolve_doc_route(self.store, "/series/arch/spec.html")
        self.assertEqual(r1["agent_id"], "arch-ed")
        self.assertEqual(r1["conversation_id"], "conv-arch")
        self.assertIn("series/arch/", r1["matched_by"])

        r2 = resolve_doc_route(self.store, "series/index.html")
        self.assertEqual(r2["agent_id"], "series-ed")

        # Segment-boundary protection: "series-v2/a.html" must NOT match "series/"
        r3 = resolve_doc_route(self.store, "series-v2/a.html")
        self.assertEqual(r3["agent_id"], "coord")
        self.assertEqual(r3["matched_by"], "default_coordinator")

        # Node routing walks upward from T-11 -> parent T-10 -> series-ed
        nodes_map = self.store.load().nodes
        rn1 = resolve_node_route(self.store, "T-11", nodes_map)
        self.assertEqual(rn1["agent_id"], "series-ed")
        self.assertEqual(rn1["matched_by"], "ancestor_node:T-10")

        # Exact match on T-10
        rn2 = resolve_node_route(self.store, "T-10", nodes_map)
        self.assertEqual(rn2["agent_id"], "series-ed")
        self.assertEqual(rn2["matched_by"], "node:T-10")

        # Unowned node T-20 falls back to default coordinator
        rn3 = resolve_node_route(self.store, "T-20", nodes_map)
        self.assertEqual(rn3["agent_id"], "coord")
        self.assertEqual(rn3["matched_by"], "default_coordinator")
        self.assertEqual(normalize_doc_prefix("/docs//series/"), "docs/series/")


class TestAgentRestAndAutoRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.root.mkdir()
        self.store = TreeStore(self.root)
        self.store.init("REST Agent Routing Test")
        self.eng = TaskTreeEngine(self.store)
        self.eng.add_node("Root", node_id="T-1")
        self.eng.add_node("Docs Track", parent_id="T-1", node_id="T-10")
        self.eng.add_node("Intro Page", parent_id="T-10", node_id="T-11")
        self.eng.add_node("Infra Track", parent_id="T-1", node_id="T-20")

        self.srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.store,
                default_target_node="T-1",
                default_target_conv="fallback-conv-99",
            ),
        )
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_rest_agents_annotations_inbox_and_events(self) -> None:
        # Before any agents registered, annotation falls back to default_target_conv
        c0, r0 = _http_json(
            f"{self.base}/api/annotations",
            method="POST",
            payload={"page_path": "misc/readme.md", "comment": "Fallback check"},
        )
        self.assertEqual(c0, 200)
        self.assertEqual(r0["annotation"]["target_agent_id"], "")
        self.assertEqual(r0["annotation"]["target_conversation_id"], "fallback-conv-99")

        # Register coordinator and series editor via POST /api/agents
        c, res = _http_json(
            f"{self.base}/api/agents",
            method="POST",
            payload={
                "agent_id": "coord",
                "display_name": "Main Coord",
                "kind": "coordinator",
                "runtime": "antigravity",
                "conversation_id": "conv-coord",
                "is_default_coordinator": True,
            },
        )
        self.assertEqual(c, 200)
        self.assertTrue(res["agent"]["is_default_coordinator"])

        c, res = _http_json(
            f"{self.base}/api/agents",
            method="POST",
            payload={
                "agent_id": "series-ed",
                "display_name": "Series Editor",
                "kind": "standalone",
                "runtime": "antigravity",
                "conversation_id": "conv-series",
                "owned_nodes": ["T-10"],
                "owned_doc_prefixes": ["/series/"],
            },
        )
        self.assertEqual(c, 200)

        # GET /api/agents reports counts and agents
        c, list_res = _http_json(f"{self.base}/api/agents")
        self.assertEqual(c, 200)
        self.assertEqual(list_res["counts"]["managed"], 2)
        self.assertEqual(len(list_res["agents"]), 2)

        # GET /api/agents/route previews doc & node routes
        c, rt = _http_json(f"{self.base}/api/agents/route?page_path=series/index.html&node_id=T-11")
        self.assertEqual(c, 200)
        self.assertEqual(rt["doc_route"]["agent_id"], "series-ed")
        self.assertEqual(rt["node_route"]["agent_id"], "series-ed")

        # POST /api/annotations auto-routes series/index.html -> series-ed
        c, a1 = _http_json(
            f"{self.base}/api/annotations",
            method="POST",
            payload={"page_path": "series/index.html", "comment": "Tighten hero"},
        )
        self.assertEqual(c, 200)
        self.assertEqual(a1["annotation"]["target_agent_id"], "series-ed")
        self.assertEqual(a1["annotation"]["target_agent_name"], "Series Editor")
        self.assertEqual(a1["annotation"]["target_conversation_id"], "conv-series")

        # Explicit target_agent_id override fills name & conv from agents.json
        c, a2 = _http_json(
            f"{self.base}/api/annotations",
            method="POST",
            payload={
                "page_path": "series/index.html",
                "comment": "Escalate to coordinator",
                "target_agent_id": "coord",
            },
        )
        self.assertEqual(c, 200)
        self.assertEqual(a2["annotation"]["target_agent_id"], "coord")
        self.assertEqual(a2["annotation"]["target_agent_name"], "Main Coord")
        self.assertEqual(a2["annotation"]["target_conversation_id"], "conv-coord")

        # POST /api/inbox auto-routes T-11 -> series-ed and T-20 -> coord
        c, i1 = _http_json(
            f"{self.base}/api/inbox",
            method="POST",
            payload={"node_id": "T-11", "text": "Fix section 2"},
        )
        self.assertEqual(c, 200)
        self.assertEqual(i1["target_agent_id"], "series-ed")
        self.assertEqual(i1["target_agent_name"], "Series Editor")

        c, i2 = _http_json(
            f"{self.base}/api/inbox",
            method="POST",
            payload={"node_id": "T-20", "text": "Check infra", "target_agent_id": "series-ed"},
        )
        self.assertEqual(c, 200)
        self.assertEqual(i2["target_agent_id"], "series-ed")

        # Event bus lifecycle: dispatch -> list -> claim -> duplicate claim rejected -> done
        c, ev_res = _http_json(
            f"{self.base}/api/agent-events",
            method="POST",
            payload={
                "from_agent": "coord",
                "to_agent": "series-ed",
                "node_id": "T-10",
                "kind": "handoff",
                "message": "Please polish intro",
                "payload": {"priority": "high"},
            },
        )
        self.assertEqual(c, 200)
        ev = ev_res["event"]
        self.assertEqual(ev["event_id"], "EV-0001")
        self.assertEqual(ev["to_conversation_id"], "conv-series")
        self.assertEqual(ev["status"], "pending")

        c, cl = _http_json(
            f"{self.base}/api/agent-events/EV-0001/claim",
            method="POST",
            payload={"claimed_by": "series-ed"},
        )
        self.assertEqual(c, 200)
        self.assertEqual(cl["event"]["status"], "claimed")

        # Second claim on same event must fail
        c_dup, _ = _http_json(
            f"{self.base}/api/agent-events/EV-0001/claim",
            method="POST",
            payload={"claimed_by": "other"},
        )
        self.assertEqual(c_dup, 400)

        c, dn = _http_json(
            f"{self.base}/api/agent-events/EV-0001/done",
            method="POST",
            payload={"status": "done", "result": "Polished and verified"},
        )
        self.assertEqual(c, 200)
        self.assertEqual(dn["event"]["status"], "done")
        self.assertEqual(dn["event"]["result"], "Polished and verified")

        # GET /api/agent-events?limit=1 returns only the latest 1 event
        _http_json(
            f"{self.base}/api/agent-events",
            method="POST",
            payload={"from_agent": "coord", "to_agent": "series-ed", "message": "Second ping"},
        )
        c_lim, ev_lim = _http_json(f"{self.base}/api/agent-events?limit=1")
        self.assertEqual(c_lim, 200)
        self.assertEqual(len(ev_lim["events"]), 1)
        self.assertEqual(ev_lim["events"][0]["event_id"], "EV-0002")


class TestAgentListenerIsolationAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.root.mkdir()
        self.store = TreeStore(self.root)
        self.store.init("Listener & Discovery Test")
        self.eng = TaskTreeEngine(self.store)
        self.eng.add_node("Root", node_id="T-1")
        self.eng.add_node("Editorial", parent_id="T-1", node_id="T-10")
        self.eng.add_node("Slide 1", parent_id="T-10", node_id="T-11")
        self.eng.add_node("Kernel", parent_id="T-1", node_id="T-20")

        ag_store = AgentStore(self.store)
        ag_store.upsert(
            "coord",
            display_name="Coordinator",
            kind="coordinator",
            conversation_id="conv-coord",
            is_default_coordinator=True,
        )
        ag_store.upsert(
            "editor",
            display_name="Series Editor",
            kind="standalone",
            conversation_id="conv-editor",
            role="docs-owner",
            owned_nodes=["T-10"],
            owned_doc_prefixes=["series/"],
        )

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_concurrent_listeners_isolate_annotations_events_and_inbox(self) -> None:
        results: dict[str, dict] = {}

        def run_listener(aid: str, max_sec: float = 2.0) -> None:
            results[aid] = listen_for_agent(
                root=self.store,
                agent_id=aid,
                api_base=self.base,
                interval=0.05,
                max_seconds=max_sec,
                include_inbox=True,
            )

        t_coord = threading.Thread(target=run_listener, args=("coord", 0.5))
        t_editor = threading.Thread(target=run_listener, args=("editor", 2.0))
        t_coord.start()
        t_editor.start()
        time.sleep(0.1)

        # Post annotation for series/index.html -> MUST wake ONLY editor, NEVER coord
        _http_json(
            f"{self.base}/api/annotations",
            method="POST",
            payload={"page_path": "series/index.html", "comment": "Fix chart label"},
        )
        t_editor.join(timeout=3)
        t_coord.join(timeout=3)

        self.assertTrue(results["editor"]["triggered"])
        self.assertEqual(len(results["editor"]["payload"]["annotations"]), 1)
        self.assertEqual(results["editor"]["payload"]["annotations"][0]["claimed_by"], "editor")
        self.assertFalse(results["coord"]["triggered"])

        # Heartbeat recorded watcher_pid & watcher_alive on both agents
        ed_rec = AgentStore(self.store).get("editor")
        self.assertEqual(ed_rec["watcher_pid"], os.getpid())
        self.assertTrue(ed_rec["watcher_alive"])

        # Now test Human Inbox routing + no duplicate wake + backward-compatible ack
        note = add_inbox_note(self.store, "T-11", "Update slide title")
        self.assertEqual(note.target_agent_id, "editor")

        # Coord must NOT claim editor's inbox note
        res_c = listen_for_agent(root=self.store, agent_id="coord", api_base=self.base, interval=0.05, max_seconds=0.15)
        self.assertFalse(res_c["triggered"])

        # Editor claims it once; note stays acked=False for legacy tt inbox --ack
        res_e1 = listen_for_agent(root=self.store, agent_id="editor", api_base=self.base, interval=0.05, max_seconds=0.5)
        self.assertTrue(res_e1["triggered"])
        self.assertEqual(len(res_e1["payload"]["inbox"]), 1)
        self.assertEqual(res_e1["payload"]["inbox"][0]["routed_claimed_by"], "editor")
        self.assertFalse(res_e1["payload"]["inbox"][0]["acked"])

        # Second listen does NOT re-wake editor for the already routed-claimed note
        res_e2 = listen_for_agent(root=self.store, agent_id="editor", api_base=self.base, interval=0.05, max_seconds=0.15)
        self.assertFalse(res_e2["triggered"])

        # Duplicate manual claim raises ValueError, while legacy ack still works
        with self.assertRaises(ValueError):
            claim_inbox_note_for_agent(self.store, note.note_id, "editor")
        acked = self.eng.ack_human_note(note.note_id)
        self.assertTrue(acked.acked)

        # Cross-agent event to coord wakes ONLY coord
        AgentEventStore(self.store).dispatch(
            from_agent="editor", to_agent="coord", node_id="T-20", kind="feedback", message="Ready for merge"
        )
        res_e3 = listen_for_agent(root=self.store, agent_id="editor", interval=0.05, max_seconds=0.12)
        self.assertFalse(res_e3["triggered"])
        res_c2 = listen_for_agent(root=self.store, agent_id="coord", interval=0.05, max_seconds=0.5)
        self.assertTrue(res_c2["triggered"])
        self.assertEqual(len(res_c2["payload"]["events"]), 1)
        self.assertEqual(res_c2["payload"]["events"][0]["claimed_by"], "coord")

    def test_antigravity_discovery_preserves_managed_bindings_and_skips_without_env(self) -> None:
        # Missing env vars -> graceful skip, no error
        old_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        old_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        try:
            skipped = discover_antigravity_conversations(self.store)
            self.assertTrue(skipped["ok"])
            self.assertTrue(skipped["skipped"])
        finally:
            if old_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
            if old_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_tok

        # Spin up a local mock Antigravity ConversationService server
        captured_headers: list[dict[str, str]] = []

        class MockAGHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                captured_headers.append(dict(self.headers.items()))
                n = int(self.headers.get("Content-Length", "0") or 0)
                req_body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                if self.path.endswith("/ListConversations"):
                    resp = {
                        "conversations": [
                            {
                                "id": "conv-editor",
                                "metadata": {"projectId": "proj-1", "parentConversationId": "conv-coord"},
                                "annotations": {"title": "Editorial Live Title"},
                                "state": {"runState": "RUN_STATE_RUNNING", "summary": "Editing"},
                            },
                            {
                                "id": "conv-new-window-1234",
                                "metadata": {"projectId": "proj-1"},
                                "annotations": {"title": "Fresh Scratch Window"},
                                "state": {"runState": "RUN_STATE_IDLE"},
                            },
                        ]
                    }
                elif self.path.endswith("/GetConversation"):
                    resp = {
                        "id": req_body.get("conversationId", ""),
                        "metadata": {"projectId": "proj-1"},
                        "annotations": {"title": "Self Conv Title"},
                        "state": {"runState": "RUN_STATE_RUNNING"},
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAGHandler)
        mock_addr = f"127.0.0.1:{mock_srv.server_address[1]}"
        mt = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        mt.start()
        try:
            res = discover_antigravity_conversations(
                self.store, project_id="proj-1", ls_address=mock_addr, csrf_token="tok-xyz"
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["skipped"])
            self.assertEqual(res["discovered_count"], 2)
            self.assertEqual(captured_headers[0].get("Connect-Protocol-Version"), "1")
            self.assertEqual(captured_headers[0].get("X-Antigravity-Csrf-Token"), "tok-xyz")

            # Managed agent: run_state & display_name refreshed, owned bindings & role PRESERVED!
            ed = AgentStore(self.store).get("editor")
            self.assertTrue(ed["managed"])
            self.assertEqual(ed["display_name"], "Editorial Live Title")
            self.assertEqual(ed["run_state"], "RUN_STATE_RUNNING")
            self.assertEqual(ed["owned_nodes"], ["T-10"])
            self.assertEqual(ed["owned_doc_prefixes"], ["series/"])
            self.assertEqual(ed["role"], "docs-owner")

            # Unmanaged window created as managed=False, status="discovered"
            disc = [a for a in AgentStore(self.store).list() if a["conversation_id"] == "conv-new-window-1234"]
            self.assertEqual(len(disc), 1)
            self.assertFalse(disc[0]["managed"])
            self.assertEqual(disc[0]["status"], "discovered")

            # CLI `tt agent register --self` + `list` + `bind` + `route` + `dispatch` + `ack-event`
            env = dict(os.environ)
            env["ANTIGRAVITY_LS_ADDRESS"] = mock_addr
            env["ANTIGRAVITY_CSRF_TOKEN"] = "tok-xyz"
            env["ANTIGRAVITY_CONVERSATION_ID"] = "conv-self-9999"
            env["ANTIGRAVITY_PROJECT_ID"] = "proj-1"
            cli_base = [sys.executable, "-m", "task_tree.cli", "--root", str(self.root)]
            p1 = subprocess.run(
                cli_base + ["agent", "register", "--self", "--role", "verifier", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            reg = json.loads(p1.stdout)
            self.assertEqual(reg["conversation_id"], "conv-self-9999")
            self.assertEqual(reg["display_name"], "Self Conv Title")
            self.assertEqual(reg["runtime"], "antigravity")

            p2 = subprocess.run(
                cli_base + ["agent", "route", "--page-path", "series/index.html", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(p2.stdout)["route"]["agent_id"], "editor")

            p3 = subprocess.run(
                cli_base + ["agent", "dispatch", "--to", "editor", "--message", "CLI ping", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            eid = json.loads(p3.stdout)["event_id"]
            p4 = subprocess.run(
                cli_base + ["agent", "ack-event", eid, "--status", "done", "--result", "OK", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(p4.stdout)["status"], "done")

            p5 = subprocess.run(
                cli_base + ["agent", "bind", reg["agent_id"], "--own-node", "T-20", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(p5.stdout)["owned_nodes"], ["T-20"])

            p6 = subprocess.run(
                cli_base + ["agent", "list", "--managed-only", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(all(a["managed"] for a in json.loads(p6.stdout)["agents"]))

            p7 = subprocess.run(
                cli_base + ["agent", "discover-antigravity", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(p7.stdout)["discovered_count"], 2)

            p8 = subprocess.run(
                cli_base + ["agent", "listen", "--id", "editor", "--interval", "0.05", "--max-seconds", "0.1"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("AGENT_LISTEN_TIMEOUT", p8.stdout)
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()


class TestManagedAgentsUiAndNamespaceContracts(unittest.TestCase):
    def test_main_board_and_annotator_agent_ui_contracts(self) -> None:
        ui_dir = REPO_ROOT / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        ann_js = (ui_dir / "doc_annotator.js").read_text(encoding="utf-8")

        for token in (
            'id="ribbon-agents"',
            'id="tab-btn-agents"',
            'id="panel-agents"',
            'id="managed-agents-list"',
            'id="discovered-agents-list"',
            'id="agent-events-list"',
            'id="inbox-route-bar"',
            'id="inbox-target-agent"',
        ):
            self.assertIn(token, index_html)

        for token in (
            "/api/agents",
            "/api/agent-events?limit=15",
            "/api/agents/route",
            "tt agent listen --id ",
            "target_agent_id",
            "data-agent-bind-form",
            "data-agent-dispatch-form",
        ):
            self.assertIn(token, app_js)

        for token in (
            "/api/agents/route?",
            "/api/agents?managed_only=1",
            "tt-ann-target-select",
            "target_agent_id",
            "target_agent_name",
            "claimed_by",
        ):
            self.assertIn(token, ann_js)

    def test_doc_annotator_css_namespace_isolation(self) -> None:
        css = (REPO_ROOT / "ui" / "doc_annotator.css").read_text(encoding="utf-8")
        cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        cleaned = re.sub(r"@keyframes\s+tt-ann-[^{]+\{(?:[^{}]|\{[^{}]*\})*\}", "", cleaned, flags=re.S)
        cleaned = re.sub(r"@media[^{]+\{", "", cleaned)
        for match in re.finditer(r"([^{}@]+)\{", cleaned):
            header = match.group(1).strip()
            if not header:
                continue
            for sel in header.split(","):
                s = sel.strip()
                if not s:
                    continue
                self.assertRegex(
                    s,
                    r"^(#tt-ann-|\.tt-ann-|mark\.tt-ann-)",
                    f"Unscoped CSS selector leaked outside tt-ann-* namespace: {s!r}",
                )


if __name__ == "__main__":
    unittest.main()
