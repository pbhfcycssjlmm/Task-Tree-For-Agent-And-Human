# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Task-Tree hygiene, CLI foolproofing, doctor, post-save hooks, and locking."""
from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from task_tree.cli import main as cli_main
from task_tree.engine import TaskTreeEngine
from task_tree.models import HumanNote
from task_tree.store import TreeStore


class TestHygieneAndLocking(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = TreeStore(self.root)
        self.store.init("Hygiene Test Tree")
        self.eng = TaskTreeEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_complete_node_prunes_buried_and_active_focus_stack_frames(self) -> None:
        t1 = self.eng.add_node("Track 1", priority="P0")
        t2 = self.eng.add_node("Track 2", priority="P0")
        t3 = self.eng.add_node("Track 3", priority="P0")
        self.eng.push_focus(t1.id, reason="start t1")
        self.eng.push_focus(t2.id, reason="switch to t2")
        self.eng.push_focus(t3.id, reason="interrupt with t3")
        # Complete buried middle frame t2 -> immediately pruned from focus_stack
        self.eng.complete_node(t2.id, evidence="done in background")
        doc = self.store.load()
        self.assertEqual([f.node_id for f in doc.focus_stack], [t1.id, t3.id])
        self.assertEqual(doc.active_node_id, t3.id)
        # Complete active top frame t3 -> pruned from stack & active cleared; pop restores t1
        self.eng.complete_node(t3.id, evidence="done top")
        doc2 = self.store.load()
        self.assertEqual([f.node_id for f in doc2.focus_stack], [t1.id])
        self.assertIsNone(doc2.active_node_id)
        restored = self.eng.pop_focus()
        self.assertEqual(restored, t1.id)
        self.assertEqual(self.store.load().active_node_id, t1.id)

    def test_push_focus_target_next_preserves_preempted_node_checkpoint(self) -> None:
        t1 = self.eng.add_node("PR CI Monitor", priority="P0")
        self.eng.push_focus(t1.id, reason="monitor ci")
        self.eng.save_checkpoint(t1.id, "Buildkite running", next_action="Wait for Buildkite green")
        t2 = self.eng.add_node("Periodic Self-Audit", priority="P0")
        self.eng.push_focus(t2.id, reason="periodic audit", target_next="Complete D1..D9 checks")
        doc = self.store.load()
        self.assertEqual(doc.nodes[t1.id].checkpoint.next_action, "Wait for Buildkite green")
        self.assertEqual(doc.nodes[t2.id].checkpoint.next_action, "Complete D1..D9 checks")

    def test_inbox_cli_no_args_lists_without_creating_empty_note(self) -> None:
        with self.assertRaises(ValueError):
            self.eng.add_human_note("", "   ")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--root", str(self.root), "inbox"])
        self.assertEqual(rc, 0)
        self.assertIn("empty", buf.getvalue().lower())
        self.assertEqual(len(self.store.load().human_inbox), 0)

        self.eng.add_human_note("", "Please prioritize A3", action="reprioritize")
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["--root", str(self.root), "inbox", "--unread"])
        self.assertEqual(rc2, 0)
        self.assertIn("Please prioritize A3", buf2.getvalue())

    def test_doctor_detects_and_repairs_legacy_stack_and_empty_note(self) -> None:
        t1 = self.eng.add_node("Done Task", priority="P0")
        self.eng.push_focus(t1.id, reason="start")
        self.eng.upsert_handle(t1.id, "h-1", "experiment", "stale job", status="running")
        # Simulate legacy corrupted tree state (done node left in stack + blank acked note)
        doc = self.store.load()
        doc.nodes[t1.id].status = "done"
        doc.human_inbox.append(HumanNote(note_id="N-1", node_id="", author="human", text="", acked=True))
        self.store.save(doc)

        rep = self.eng.audit_health()
        codes = {it["code"] for it in rep["issues"]}
        self.assertFalse(rep["ok"])
        self.assertIn("ACTIVE_NODE_TERMINAL", codes)
        self.assertIn("TERMINAL_IN_FOCUS_STACK", codes)
        self.assertIn("RUNNING_HANDLE_ON_TERMINAL_NODE", codes)
        self.assertIn("EMPTY_HUMAN_NOTE", codes)

        fixed = self.eng.repair_health()
        self.assertIn(t1.id, fixed["pruned_frames"])
        self.assertIn("N-1", fixed["dropped_notes"])
        rep2 = self.eng.audit_health()
        self.assertTrue(rep2["ok"])

    def test_post_save_hook_runs_on_done_without_recursion_on_ext_set(self) -> None:
        t1 = self.eng.add_node("Hooked Task", priority="P0")
        marker = self.root / "hook_hits.txt"
        cmd = f"python3 -c \"open({str(marker)!r}, 'a').write( __import__('os').environ.get('TASKTREE_EVENT_TYPE','') + '\\n' )\""
        with patch.dict(os.environ, {"TASKTREE_POST_SAVE_CMD": cmd}, clear=False):
            self.eng.complete_node(t1.id, evidence="ok")
            self.eng.set_extension("demo", {"title": "Demo", "status": "ok"})
        lines = marker.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["done"])

    def test_concurrent_thread_mutations_do_not_lose_updates(self) -> None:
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                eng = TaskTreeEngine(self.store)
                eng.add_node(f"Concurrent Task {idx}", priority="P1")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.load().nodes), 12)

    def test_atomic_claim_and_add_with_claim_cli(self) -> None:
        focus = self.eng.add_node("Primary Focus", priority="P0")
        self.eng.push_focus(focus.id, reason="keep focus intact")
        # Plain tt add stays safely pending
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--root", str(self.root), "add", "Pending Leaf", "--tag", "track:alpha"])
        self.assertEqual(rc, 0)
        doc = self.store.load()
        pending_id = [n.id for n in doc.nodes.values() if n.title == "Pending Leaf"][0]
        self.assertEqual(doc.nodes[pending_id].status, "pending")
        self.assertEqual(doc.nodes[pending_id].async_handles, [])

        # tt claim atomically sets in_progress + running handle without clobbering focus
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main([
                "--root", str(self.root), "claim", pending_id,
                "--handle-id", "job-alpha-1", "--kind", "experiment", "--label", "Alpha Run", "--ref", "PID=123",
            ])
        self.assertEqual(rc2, 0)
        doc2 = self.store.load()
        self.assertEqual(doc2.nodes[pending_id].status, "in_progress")
        self.assertEqual(len(doc2.nodes[pending_id].async_handles), 1)
        self.assertEqual(doc2.nodes[pending_id].async_handles[0].status, "running")
        self.assertEqual(doc2.active_node_id, focus.id)

        # tt add --claim-handle-id atomically creates in_progress node with running handle
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli_main([
                "--root", str(self.root), "add", "Claimed On Create",
                "--claim-handle-id", "job-beta-1", "--claim-kind", "experiment",
                "--claim-label", "Beta Run", "--claim-ref", "worker-2",
            ])
        self.assertEqual(rc3, 0)
        doc3 = self.store.load()
        claimed = [n for n in doc3.nodes.values() if n.title == "Claimed On Create"][0]
        self.assertEqual(claimed.status, "in_progress")
        self.assertEqual(claimed.async_handles[0].handle_id, "job-beta-1")
        self.assertEqual(claimed.async_handles[0].status, "running")
        self.assertEqual(doc3.active_node_id, focus.id)

        # Cannot claim terminal node
        self.eng.complete_node(claimed.id, evidence="done")
        with self.assertRaises(ValueError):
            self.eng.claim_node(claimed.id, "job-again", "experiment", "retry")

    def test_doctor_detects_orphan_active_task_fresh_and_stale(self) -> None:
        parent = self.eng.add_node("Parent Track", priority="P0")
        self.eng.update_node(parent.id, status="in_progress")
        fresh_orphan = self.eng.add_node("Fresh Unclaimed Leaf", parent_id=parent.id)
        self.eng.update_node(fresh_orphan.id, status="in_progress")
        stale_orphan = self.eng.add_node("Stale Unclaimed Leaf", parent_id=parent.id)
        self.eng.update_node(stale_orphan.id, status="in_progress")
        self.eng.upsert_handle(stale_orphan.id, "old-h", "experiment", "finished", status="done")
        healthy = self.eng.add_node("Claimed Leaf", parent_id=parent.id, claim_handle_id="live-h", claim_label="Running")

        # Backdate stale_orphan updated_at by 90 minutes
        doc = self.store.load()
        doc.nodes[stale_orphan.id].updated_at = "2020-01-01T00:00:00Z"
        self.store.save(doc)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--root", str(self.root), "doctor", "--orphan-minutes", "30", "--json"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        orphans = {it["node_id"]: it for it in rep["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"}
        self.assertNotIn(parent.id, orphans)
        self.assertNotIn(healthy.id, orphans)
        self.assertIn(fresh_orphan.id, orphans)
        self.assertNotIn("stale_minutes", orphans[fresh_orphan.id])
        self.assertIn(stale_orphan.id, orphans)
        self.assertGreater(orphans[stale_orphan.id]["stale_minutes"], 30.0)


if __name__ == "__main__":
    unittest.main()
