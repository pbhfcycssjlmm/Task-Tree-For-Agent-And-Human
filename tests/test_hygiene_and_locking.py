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


if __name__ == "__main__":
    unittest.main()
