# SPDX-License-Identifier: Apache-2.0
"""Tests for v0.2.0 parallel resource pool guards, self-audit gates, and Antigravity hooks."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from task_tree.engine import TaskTreeEngine
from task_tree.hooks_adapter import emit_pre_invocation, emit_pre_tool_use, emit_session_start
from task_tree.store import TreeStore


class TestParallelAndAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = TreeStore(self.root)
        self.store.init("Parallel + Audit Demo")
        self.eng = TaskTreeEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resource_exclusion_and_conflict_guards(self) -> None:
        self.eng.set_resource("gpu-node-1", group="a5", status="idle")
        self.eng.set_resource("gpu-node-2", group="a5", status="idle")
        self.eng.set_resource("gpu-node-9", group="a5", status="excluded", note="colleague reserved")

        t1 = self.eng.add_node("Exp A", tags=["a5"])
        t2 = self.eng.add_node("Exp B", tags=["a5"])
        t3 = self.eng.add_node("Exp C", tags=["a5"])

        # Excluded node hard-blocked
        with self.assertRaises(ValueError):
            self.eng.upsert_handle(t1.id, "job-excl", "experiment", "Illegal", resource="gpu-node-9")

        # Parallel dispatch assigns 2 idle nodes to 2 independent tasks
        plan = self.eng.plan_parallel_dispatch(group="a5")
        self.assertEqual(len(plan["assignments"]), 2)
        self.assertEqual({a["resource_id"] for a in plan["assignments"]}, {"gpu-node-1", "gpu-node-2"})

        # Lease node-1 to t1 -> node-1 conflict blocked for t2, node-2 succeeds
        self.eng.upsert_handle(t1.id, "job-1", "experiment", "Run A", resource="gpu-node-1")
        with self.assertRaises(ValueError):
            self.eng.upsert_handle(t2.id, "job-2", "experiment", "Run B", resource="gpu-node-1")
        self.eng.upsert_handle(t2.id, "job-2", "experiment", "Run B", resource="gpu-node-2")

        # Now 0 idle slots in a5 -> dispatch returns 0 assignments
        self.assertEqual(len(self.eng.plan_parallel_dispatch(group="a5")["assignments"]), 0)

        # Completing t1 & job-1 releases gpu-node-1 for t3
        self.eng.upsert_handle(t1.id, "job-1", "experiment", "Run A", status="done", resource="gpu-node-1")
        self.eng.complete_node(t1.id, evidence="exp A passed")
        plan2 = self.eng.plan_parallel_dispatch(group="a5")
        self.assertEqual(len(plan2["assignments"]), 1)
        self.assertEqual(plan2["assignments"][0]["resource_id"], "gpu-node-1")
        self.assertEqual(plan2["assignments"][0]["node_id"], t3.id)

    def test_self_audit_cadence_and_per_dimension_gate(self) -> None:
        dims = ["1. Goal alignment", "2. Fairness & ablation", "3. Code hygiene"]
        self.eng.configure_audit(name="3-Dim Audit", every_n_done=2, every_hours=12.0, dimensions=dims)

        t1 = self.eng.add_node("Task 1", status="in_progress")
        t2 = self.eng.add_node("Task 2")
        self.eng.complete_node(t1.id, evidence="done 1")
        self.assertFalse(self.eng.audit_status()["overdue"])

        self.eng.complete_node(t2.id, evidence="done 2")
        st = self.eng.audit_status()
        self.assertTrue(st["overdue"])
        self.assertIn("SELF-AUDIT OVERDUE", self.eng.render_resume_markdown())

        # Spawn P0 audit node pre-populated with all 3 criteria
        t3 = self.eng.add_node("Task 3", status="in_progress")
        an = self.eng.spawn_audit()
        self.assertEqual(an.priority, "P0")
        self.assertEqual(an.acceptance_criteria, dims)

        # Incomplete checklist hard-rejected
        with self.assertRaises(ValueError):
            self.eng.complete_audit(an.id, checks={dims[0]: {"status": "pass", "finding": "ok"}})

        # Empty finding hard-rejected
        with self.assertRaises(ValueError):
            self.eng.complete_audit(an.id, checks={d: {"status": "pass", "finding": ""} for d in dims})

        # Complete all 3 dimensions -> passes & clears overdue
        rec = self.eng.complete_audit(
            an.id,
            checks={d: {"status": "pass", "finding": f"Verified {d}"} for d in dims},
            report_path="audits/r1.md",
            summary="All 3 dims verified",
        )
        self.assertEqual(rec.audit_id, "A-1")
        self.assertFalse(self.eng.audit_status()["overdue"])
        self.assertEqual(self.eng.pop_focus(), t3.id)

    def test_antigravity_hooks_adapter(self) -> None:
        self.eng.set_resource("a5-60015", group="a5", status="excluded", note="colleague GLM")
        self.eng.add_node("Main work", status="in_progress")

        # SessionStart injects resume markdown
        ss = emit_session_start(self.store, {"conversationId": "c1"})
        self.assertIn("Task-Tree Resume", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

        # PreInvocation injects on invocationNum=0, debounces duplicate call, skips invocationNum>0
        pi0 = emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 0, "initialNumSteps": 5})
        self.assertTrue(pi0.get("injectSteps"))
        pi_dup = emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 0, "initialNumSteps": 6})
        self.assertEqual(pi_dup, {})
        pi_sub = emit_pre_invocation(self.store, {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 7})
        self.assertEqual(pi_sub, {})

        # PreToolUse hard-blocks excluded port 60015, allows idle port 60014
        deny = emit_pre_tool_use(self.store, {"toolCall": {"name": "run_command", "args": {"CommandLine": "ssh -p 60015 root@host"}}})
        self.assertEqual(deny["decision"], "deny")
        allow = emit_pre_tool_use(self.store, {"toolCall": {"name": "run_command", "args": {"CommandLine": "ssh -p 60014 root@host"}}})
        self.assertEqual(allow["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
