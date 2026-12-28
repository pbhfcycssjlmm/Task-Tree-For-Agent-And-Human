# SPDX-License-Identifier: Apache-2.0
"""Unit tests for TaskTreeEngine: hierarchy, Focus/Interrupt preemption stack, gates & resume."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from task_tree.engine import TaskTreeEngine
from task_tree.store import TreeStore


class TestTaskTreeEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TreeStore(Path(self.tmp.name))
        self.store.init("Cloud Inference Campaign", "Test project")
        self.eng = TaskTreeEngine(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_focus_push_preempt_and_pop_restores_original_node(self) -> None:
        root = self.eng.add_node("Qwen4 Cloud Service", priority="P0")
        mme = self.eng.add_node("Run A5 v0.36.0 MME-2374", parent_id=root.id, priority="P0")
        urgent = self.eng.add_node("Build Task-Tree Tool", parent_id=root.id, priority="P0")

        # Start working on MME
        self.eng.push_focus(mme.id, reason="start primary lane")
        doc = self.store.load()
        self.assertEqual(doc.active_node_id, mme.id)
        self.assertEqual(doc.nodes[mme.id].status, "in_progress")

        # Interrupt with urgent task -> MME is preempted with checkpoint!
        self.eng.push_focus(
            urgent.id,
            reason="user urgent request",
            checkpoint_summary="Parquet shards downloaded on SFS",
            checkpoint_next="Unpack shards and launch A5 MME",
        )
        doc = self.store.load()
        self.assertEqual(doc.active_node_id, urgent.id)
        self.assertEqual(doc.nodes[urgent.id].status, "in_progress")
        self.assertEqual(doc.nodes[mme.id].status, "preempted")
        self.assertIsNotNone(doc.nodes[mme.id].checkpoint)
        self.assertIn("Parquet", doc.nodes[mme.id].checkpoint.summary)
        self.assertEqual([f.node_id for f in doc.focus_stack], [mme.id, urgent.id])

        # Complete urgent task and pop -> automatically restores MME!
        self.eng.complete_node(urgent.id, evidence="Unit tests passing", ref="commit:abc123")
        restored = self.eng.pop_focus()
        doc = self.store.load()
        self.assertEqual(restored, mme.id)
        self.assertEqual(doc.active_node_id, mme.id)
        self.assertEqual(doc.nodes[mme.id].status, "in_progress")
        self.assertEqual([f.node_id for f in doc.focus_stack], [mme.id])

    def test_completion_gate_requires_evidence_when_criteria_present(self) -> None:
        n = self.eng.add_node(
            "Verify lossless MME",
            acceptance_criteria=["MME >= 2162.5", "0 errors"],
        )
        with self.assertRaises(ValueError):
            self.eng.complete_node(n.id, evidence="")
        done = self.eng.complete_node(n.id, evidence="MME=2191.74, errors=0", ref="run:s31")
        self.assertEqual(done.status, "done")
        self.assertEqual(len(done.evidence), 1)

    def test_compaction_proof_resume_and_human_inbox(self) -> None:
        root = self.eng.add_node("Root Program", priority="P0")
        a = self.eng.add_node("Task A", parent_id=root.id, priority="P0")
        b = self.eng.add_node("Urgent B", parent_id=root.id, priority="P0")
        self.eng.push_focus(a.id, reason="main")
        self.eng.upsert_handle(a.id, "job-1", "experiment", "A5 S25 MME", status="running", ref="node14")
        self.eng.push_focus(b.id, reason="interrupt", checkpoint_summary="Saved A", checkpoint_next="Resume A")
        note = self.eng.add_human_note(a.id, "Prioritize A5 MME after B", action="reprioritize")

        pkt = self.eng.build_resume_packet()
        self.assertEqual(pkt["active"]["id"], b.id)
        self.assertEqual([x["id"] for x in pkt["active_lineage"]], [root.id, b.id])
        self.assertEqual(len(pkt["suspended_stack"]), 1)
        self.assertEqual(pkt["suspended_stack"][0]["id"], a.id)
        self.assertEqual(len(pkt["running_handles"]), 1)
        self.assertEqual(len(pkt["unread_human_notes"]), 1)

        text = self.eng.render_resume_markdown()
        self.assertIn("Urgent B", text)
        self.assertIn("Saved A", text)
        self.assertIn("Prioritize A5 MME", text)
        self.assertLess(len(text), 2500)

        self.eng.ack_human_note(note.note_id)
        self.assertEqual(len(self.eng.build_resume_packet()["unread_human_notes"]), 0)

    def test_dependency_cycle_rejected_and_rollup_progress(self) -> None:
        p = self.eng.add_node("Parent")
        c1 = self.eng.add_node("Child 1", parent_id=p.id)
        c2 = self.eng.add_node("Child 2", parent_id=p.id, depends_on=[c1.id])
        self.assertTrue(self.eng.is_ready(self.store.load(), c1))
        self.assertFalse(self.eng.is_ready(self.store.load(), c2))
        with self.assertRaises(ValueError):
            self.eng.add_dependency(c1.id, c2.id)
        self.eng.complete_node(c1.id, evidence="ok")
        doc = self.store.load()
        self.assertTrue(self.eng.is_ready(doc, doc.nodes[c2.id]))
        self.assertEqual(self.eng.rollup_progress(doc, p.id)["pct"], 50.0)


if __name__ == "__main__":
    unittest.main()
