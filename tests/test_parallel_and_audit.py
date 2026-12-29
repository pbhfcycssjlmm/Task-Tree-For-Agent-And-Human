# SPDX-License-Identifier: Apache-2.0
"""Tests for generic Task-Tree v0.2.0 interfaces: ready_batch, checklist gates, extensions, hooks."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from task_tree.engine import TaskTreeEngine
from task_tree.hooks_adapter import emit_pre_invocation, emit_session_start
from task_tree.store import TreeStore


class TestGenericExtensionsAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = TreeStore(self.root)
        self.store.init("Generic Extensible Tree")
        self.eng = TaskTreeEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ready_batch_respects_deps_handles_and_exclusive_tags(self) -> None:
        t1 = self.eng.add_node("Exp A1", tags=["pool-a", "exclusive:shared-cache"])
        t2 = self.eng.add_node("Exp A2", tags=["pool-a", "exclusive:shared-cache"])
        t3 = self.eng.add_node("Exp A3", tags=["pool-a"])
        t4 = self.eng.add_node("Exp A4", tags=["pool-a"], depends_on=[t3.id])

        # t1 & t2 share exclusive:shared-cache, t4 depends on t3 -> only t1 + t3 returned
        batch = self.eng.ready_batch(limit=4, tag="pool-a")
        self.assertEqual([x["id"] for x in batch], [t1.id, t3.id])

        # Running handle on t1 hides t1 and allows t2 to enter batch
        self.eng.upsert_handle(t1.id, "job-1", "experiment", "Running A1", status="running")
        batch2 = self.eng.ready_batch(limit=4, tag="pool-a")
        self.assertEqual([x["id"] for x in batch2], [t2.id, t3.id])

        # Completing t3 unlocks t4
        self.eng.complete_node(t3.id, evidence="done")
        batch3 = self.eng.ready_batch(limit=4, tag="pool-a")
        self.assertEqual([x["id"] for x in batch3], [t2.id, t4.id])

    def test_structured_checklist_gate_and_extensions(self) -> None:
        n = self.eng.add_node(
            "Milestone Review",
            priority="P0",
            checklist=["d1=Goal alignment", "d2=Data fairness", "d3=Code hygiene"],
            metadata={"kind": "review"},
        )
        # Cannot close while checklist items are pending or missing notes
        with self.assertRaises(ValueError):
            self.eng.complete_node(n.id, evidence="tried to skip")

        self.eng.update_check_item(n.id, "d1", status="pass", note="Verified goal")
        self.eng.update_check_item(n.id, "d2", status="fixed", note="Aligned baseline")
        self.eng.update_check_item(n.id, "d3", status="pass", note="")
        with self.assertRaises(ValueError):
            self.eng.complete_node(n.id, evidence="d3 still has empty note")

        # Failed checklist item MUST be blocked even when note is non-empty!
        self.eng.update_check_item(n.id, "d3", status="fail", note="Found blocking regression")
        with self.assertRaises(ValueError):
            self.eng.complete_node(n.id, evidence="tried to close with failed check")

        self.eng.update_check_item(n.id, "d3", status="deferred", note="Tracked in follow-up node")
        done = self.eng.complete_node(n.id, evidence="All 3 checklist items verified")
        self.assertEqual(done.status, "done")

        # Generic extension panel roundtrip
        self.eng.set_extension("custom_panel", {"title": "Custom Gate", "status": "ok", "banner": "All clear"})
        pkt = self.eng.build_resume_packet()
        self.assertEqual(pkt["extensions"]["custom_panel"]["title"], "Custom Gate")
        self.eng.set_extension("custom_panel", None)
        self.assertNotIn("custom_panel", self.eng.build_resume_packet()["extensions"])

    def test_generic_hooks_adapter_with_extra_context_provider(self) -> None:
        self.eng.add_node("Main work", status="in_progress")
        ss = emit_session_start(self.store, {"conversationId": "c1"}, extra_context_cmd="echo 'CUSTOM_EXT_LINE'")
        msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Task-Tree Resume", msg)
        self.assertIn("CUSTOM_EXT_LINE", msg)

        pi0 = emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 0, "initialNumSteps": 5})
        self.assertTrue(pi0.get("injectSteps"))
        self.assertEqual(emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 0, "initialNumSteps": 6}), {})
        self.assertEqual(emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 7}), {})


if __name__ == "__main__":
    unittest.main()
