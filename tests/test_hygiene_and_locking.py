# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Task-Tree hygiene, CLI foolproofing, doctor, post-save hooks, and locking."""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from task_tree.cli import main as cli_main
from task_tree.engine import TaskTreeEngine
from task_tree.mcp_server import handle_rpc
from task_tree.models import AsyncHandle, HumanNote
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

    def test_tt_run_managed_command_success_failure_and_sigterm(self) -> None:
        node = self.eng.add_node("Managed Run Leaf", priority="P0")
        rc_ok = cli_main([
            "--root", str(self.root), "run", node.id,
            "--handle-id", "run-ok", "--kind", "experiment", "--label", "Exit Zero",
            "--lease-minutes", "20", "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(rc_ok, 0)
        h_ok = [h for h in self.store.load().nodes[node.id].async_handles if h.handle_id == "run-ok"][0]
        self.assertEqual(h_ok.status, "done")
        self.assertIsNotNone(h_ok.pid)
        self.assertGreater(h_ok.pid, 0)
        self.assertEqual(h_ok.lease_minutes, 20)
        self.assertIn("exit=0", h_ok.ref)
        # Roundtrip AsyncHandle to_dict/from_dict
        rt = AsyncHandle.from_dict(h_ok.to_dict())
        self.assertEqual((rt.pid, rt.lease_minutes, rt.heartbeat_file), (h_ok.pid, 20, None))

        rc_fail = cli_main([
            "--root", str(self.root), "run", node.id,
            "--handle-id", "run-fail", "--", sys.executable, "-c", "import sys; sys.exit(3)",
        ])
        self.assertEqual(rc_fail, 3)
        h_fail = [h for h in self.store.load().nodes[node.id].async_handles if h.handle_id == "run-fail"][0]
        self.assertEqual(h_fail.status, "failed")
        self.assertIn("exit=3", h_fail.ref)

        # SIGTERM to `tt run` wrapper must still finalize handle to failed via finally:
        repo_root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(repo_root))
        wrapper = subprocess.Popen(
            [
                sys.executable, "-m", "task_tree", "--root", str(self.root),
                "run", node.id, "--handle-id", "run-sigterm", "--label", "Sleep Job",
                "--", sys.executable, "-c", "import time; time.sleep(30)",
            ],
            env=env,
        )
        try:
            deadline = time.time() + 10.0
            seen_running = False
            while time.time() < deadline:
                handles = {h.handle_id: h for h in self.store.load().nodes[node.id].async_handles}
                if "run-sigterm" in handles and handles["run-sigterm"].status == "running" and handles["run-sigterm"].pid:
                    seen_running = True
                    break
                time.sleep(0.05)
            self.assertTrue(seen_running, "tt run did not register running PID in time")
            wrapper.send_signal(signal.SIGTERM)
            rc_sig = wrapper.wait(timeout=10)
            self.assertNotEqual(rc_sig, 0)
        finally:
            if wrapper.poll() is None:
                wrapper.kill()
                wrapper.wait(timeout=5)
        h_sig = [h for h in self.store.load().nodes[node.id].async_handles if h.handle_id == "run-sigterm"][0]
        self.assertEqual(h_sig.status, "failed")
        self.assertIsNotNone(h_sig.pid)

    def test_dead_pid_handle_reap_and_orphan_cascade(self) -> None:
        # Spawn and reap a real short-lived subprocess so its PID is genuinely dead
        short = subprocess.Popen([sys.executable, "-c", "pass"])
        short.wait(timeout=5)
        dead_pid = short.pid

        dead_leaf = self.eng.add_node("Dead PID Leaf", priority="P0")
        live_leaf = self.eng.add_node("Live PID Leaf", priority="P0")
        self.eng.claim_node(dead_leaf.id, "h-dead", "experiment", "Crashed worker", ref="host-a", pid=dead_pid)
        self.eng.claim_node(live_leaf.id, "h-live", "experiment", "Current test proc", pid=os.getpid())
        # Backdate live_leaf handle updated_at to prove live OS PID is never flagged stale
        doc = self.store.load()
        doc.nodes[live_leaf.id].async_handles[0].updated_at = "2020-01-01T00:00:00Z"
        self.store.save(doc)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--root", str(self.root), "doctor", "--json"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        dead_issues = [it for it in rep["issues"] if it["code"] == "DEAD_PID_HANDLE"]
        orphan_ids = {it["node_id"] for it in rep["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"}
        self.assertEqual(len(dead_issues), 1)
        self.assertEqual(dead_issues[0]["node_id"], dead_leaf.id)
        self.assertEqual(dead_issues[0]["pid"], dead_pid)
        # Dead PID handle must NOT mask ORPHAN_ACTIVE_TASK!
        self.assertIn(dead_leaf.id, orphan_ids)
        # Live PID handle keeps live_leaf completely healthy
        self.assertNotIn(live_leaf.id, {it["node_id"] for it in rep["issues"]})

        # `tt doctor --fix` auto-reaps dead PID to failed + cascades ORPHAN_ACTIVE_TASK
        buf_fix = io.StringIO()
        with redirect_stdout(buf_fix):
            rc_fix = cli_main(["--root", str(self.root), "doctor", "--fix", "--json"])
        self.assertEqual(rc_fix, 0)
        rep_fix = json.loads(buf_fix.getvalue())
        self.assertEqual(len(rep_fix["repaired"]["reaped_handles"]), 1)
        self.assertEqual(rep_fix["repaired"]["reaped_handles"][0]["pid"], dead_pid)
        h_after = self.store.load().nodes[dead_leaf.id].async_handles[0]
        self.assertEqual(h_after.status, "failed")
        self.assertIn("auto-reaped: local pid exited", h_after.ref)
        self.assertEqual([it for it in rep_fix["issues"] if it["code"] == "DEAD_PID_HANDLE"], [])
        self.assertIn(dead_leaf.id, {it["node_id"] for it in rep_fix["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"})

    def test_stale_handle_lease_ttl_heartbeat_file_and_mcp(self) -> None:
        hb_live = self.root / "hb_live.json"
        hb_live.write_text(json.dumps({"status": "running", "step": 10}), encoding="utf-8")
        hb_done = self.root / "hb_done.json"
        hb_done.write_text(json.dumps({"status": "done", "rc": 0}), encoding="utf-8")
        hb_old = self.root / "hb_old.json"
        hb_old.write_text(json.dumps({"status": "running"}), encoding="utf-8")
        old_ts = time.time() - 3600 * 3
        os.utime(hb_old, (old_ts, old_ts))

        n_lease = self.eng.add_node("Lease Expired", claim_handle_id="h-lease", claim_label="Remote", claim_lease_minutes=15)
        n_cron = self.eng.add_node("Cron Job", claim_handle_id="h-cron", claim_kind="cron", claim_label="Periodic")
        n_hb_ok = self.eng.add_node("HB Fresh", claim_handle_id="h-hb-ok", claim_label="Fresh HB", claim_heartbeat_file=str(hb_live))
        n_hb_done = self.eng.add_node("HB Done", claim_handle_id="h-hb-done", claim_label="Ended HB", claim_heartbeat_file=str(hb_done))
        n_hb_old = self.eng.add_node("HB Old", claim_handle_id="h-hb-old", claim_label="Stale HB", claim_lease_minutes=20, claim_heartbeat_file=str(hb_old))

        doc = self.store.load()
        for nid in (n_lease.id, n_cron.id, n_hb_ok.id):
            doc.nodes[nid].async_handles[0].updated_at = "2020-01-01T00:00:00Z"
        self.store.save(doc)

        rep = self.eng.audit_health(default_lease_minutes=45.0)
        stale_by_node = {it["node_id"]: it for it in rep["issues"] if it["code"] == "STALE_HANDLE"}
        orphan_ids = {it["node_id"] for it in rep["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"}
        # Lease expired, heartbeat terminal JSON, and heartbeat stale mtime all caught + cascade orphan
        for nid in (n_lease.id, n_hb_done.id, n_hb_old.id):
            self.assertIn(nid, stale_by_node)
            self.assertIn("stale_minutes", stale_by_node[nid])
            self.assertIn(nid, orphan_ids)
        self.assertEqual(stale_by_node[n_hb_done.id]["heartbeat_status"], "done")
        # Cron and fresh-mtime heartbeat stay alive
        self.assertNotIn(n_cron.id, stale_by_node)
        self.assertNotIn(n_cron.id, orphan_ids)
        self.assertNotIn(n_hb_ok.id, stale_by_node)
        self.assertNotIn(n_hb_ok.id, orphan_ids)

        # MCP tt_claim / tt_handle / tt_doctor pass-through
        r_claim = handle_rpc(self.store, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tt_claim", "arguments": {
                "node_id": n_lease.id, "handle_id": "h-lease", "label": "Refreshed",
                "pid": os.getpid(), "lease_minutes": 30, "heartbeat_file": str(hb_live),
            }},
        })
        self.assertIn("CLAIMED:", r_claim["result"]["content"][0]["text"])
        h_ref = self.store.load().nodes[n_lease.id].async_handles[0]
        self.assertEqual((h_ref.pid, h_ref.lease_minutes, h_ref.heartbeat_file), (os.getpid(), 30, str(hb_live)))

    def test_tt_watch_rearm_hit_extra_cmd_and_ignore_fingerprint(self) -> None:
        # 1. Clean tree -> WATCH_REARM after max-seconds
        self.eng.add_node("Healthy", claim_handle_id="h-ok", claim_label="Live", claim_pid=os.getpid())
        buf_rearm = io.StringIO()
        with redirect_stdout(buf_rearm):
            rc1 = cli_main(["--root", str(self.root), "watch", "--interval", "0.05", "--max-seconds", "0.15"])
        self.assertEqual(rc1, 0)
        self.assertEqual(buf_rearm.getvalue().strip(), "WATCH_REARM")

        # 2. Unread inbox + dead PID -> immediate alert + FINGERPRINT=<16-hex>
        short = subprocess.Popen([sys.executable, "-c", "pass"])
        short.wait(timeout=5)
        n_dead = self.eng.add_node("Dead Leaf", claim_handle_id="h-dead", claim_label="Crashed", claim_pid=short.pid)
        self.eng.add_human_note(n_dead.id, "Please check crashed worker", action="comment")

        buf_hit = io.StringIO()
        with redirect_stdout(buf_hit):
            rc2 = cli_main(["--root", str(self.root), "watch", "--interval", "0.05", "--max-seconds", "2"])
        self.assertEqual(rc2, 0)
        out2 = buf_hit.getvalue()
        self.assertIn("Unread Human Inbox (1)", out2)
        self.assertIn("DEAD_PID_HANDLE (1)", out2)
        self.assertIn("ORPHAN_ACTIVE_TASK (1)", out2)
        fp = [ln.split("=", 1)[1] for ln in out2.splitlines() if ln.startswith("FINGERPRINT=")][0]
        self.assertEqual(len(fp), 16)

        # 3. Ignoring current fingerprint -> WATCH_REARM
        buf_ign = io.StringIO()
        with redirect_stdout(buf_ign):
            rc3 = cli_main([
                "--root", str(self.root), "watch",
                "--interval", "0.05", "--max-seconds", "0.15", "--ignore-fingerprint", fp,
            ])
        self.assertEqual(rc3, 0)
        self.assertEqual(buf_ign.getvalue().strip(), "WATCH_REARM")

        # 4. --extra-alert-cmd changes alert payload -> wakes immediately even with previous ignore fp
        buf_ext = io.StringIO()
        with redirect_stdout(buf_ext):
            rc4 = cli_main([
                "--root", str(self.root), "watch",
                "--interval", "0.05", "--max-seconds", "2", "--ignore-fingerprint", fp,
                "--extra-alert-cmd", "echo '- EXTERNAL_EVENT: new relay arrived'",
            ])
        self.assertEqual(rc4, 0)
        self.assertIn("EXTERNAL_EVENT: new relay arrived", buf_ext.getvalue())
        fp4 = [ln.split("=", 1)[1] for ln in buf_ext.getvalue().splitlines() if ln.startswith("FINGERPRINT=")][0]
        self.assertNotEqual(fp4, fp)

    def test_win32_is_pid_alive_uses_openprocess_without_os_kill(self) -> None:
        import ctypes
        import sys
        from unittest import mock

        closed: list[int] = []

        class _Fn:
            def __init__(self, fn: object) -> None:
                self._fn = fn
                self.argtypes: object = None
                self.restype: object = None

            def __call__(self, *args: object) -> object:
                return self._fn(*args)  # type: ignore[operator]

        class _FakeKernel32:
            def __init__(self, handle: int, exit_code: int, get_ok: int = 1) -> None:
                def _open(access: int, inherit: bool, pid: int) -> int:
                    assert access == 0x1000
                    assert inherit is False
                    return handle

                def _get_exit(h: int, code_ptr: object) -> int:
                    code_ptr._obj.value = exit_code  # type: ignore[attr-defined]
                    return get_ok

                def _close(h: int) -> int:
                    closed.append(h)
                    return 1

                self.OpenProcess = _Fn(_open)
                self.GetExitCodeProcess = _Fn(_get_exit)
                self.CloseHandle = _Fn(_close)

        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            os, "kill", side_effect=AssertionError("os.kill must never be called on win32")
        ):
            # 1. Running process (64-bit HANDLE > 2^31, STILL_ACTIVE == 259) -> True + CloseHandle + argtypes/restype
            k1 = _FakeKernel32(0x1_0000_0065, 259)
            with mock.patch.object(ctypes, "WinDLL", return_value=k1, create=True):
                self.assertTrue(TaskTreeEngine._is_pid_alive(12345))
            self.assertEqual(closed[-1], 0x1_0000_0065)
            self.assertIs(k1.OpenProcess.restype, ctypes.c_void_p)
            self.assertEqual(k1.CloseHandle.argtypes, [ctypes.c_void_p])

            # 2. Exited process (exit_code == 0) -> False + CloseHandle
            with mock.patch.object(ctypes, "WinDLL", return_value=_FakeKernel32(102, 0), create=True):
                self.assertFalse(TaskTreeEngine._is_pid_alive(12345))
            self.assertEqual(closed[-1], 102)

            # 3. OpenProcess denied (ERROR_ACCESS_DENIED == 5) -> True (alive, privileged)
            with mock.patch.object(ctypes, "WinDLL", return_value=_FakeKernel32(0, 0), create=True), \
                 mock.patch.object(ctypes, "get_last_error", return_value=5, create=True):
                self.assertTrue(TaskTreeEngine._is_pid_alive(12345))

            # 4. OpenProcess invalid param (87) -> False (dead/non-existent)
            with mock.patch.object(ctypes, "WinDLL", return_value=_FakeKernel32(0, 0), create=True), \
                 mock.patch.object(ctypes, "get_last_error", return_value=87, create=True):
                self.assertFalse(TaskTreeEngine._is_pid_alive(12345))

    def test_rearm_grace_suppresses_transient_clean_exit_without_weakening_dead_pid(self) -> None:
        # 1. Cleanly exited handle (`status="done"`, updated just now) gets default 2m REARM grace
        rearm_leaf = self.eng.add_node("Rearm Watcher", priority="P0")
        self.eng.claim_node(rearm_leaf.id, "w-1", "watcher", "20m watcher", pid=os.getpid())
        self.eng.upsert_handle(rearm_leaf.id, "w-1", "watcher", "20m watcher", status="done", ref="exit=0")
        rep_grace = self.eng.audit_health(rearm_grace_minutes=2.0)
        orphan_ids = {it["node_id"] for it in rep_grace["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"}
        self.assertNotIn(rearm_leaf.id, orphan_ids)

        # 2. Disabling grace (rearm_grace_minutes=0) or exceeding 2m window immediately flags orphan
        rep_nograce = self.eng.audit_health(rearm_grace_minutes=0.0)
        self.assertIn(rearm_leaf.id, {it["node_id"] for it in rep_nograce["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"})

        # 3. Failed handle (`status="failed"`) NEVER gets REARM grace
        failed_leaf = self.eng.add_node("Failed Watcher", priority="P0")
        self.eng.claim_node(failed_leaf.id, "w-fail", "watcher", "crashed", pid=os.getpid())
        self.eng.upsert_handle(failed_leaf.id, "w-fail", "watcher", "crashed", status="failed", ref="exit=1")
        rep_fail = self.eng.audit_health(rearm_grace_minutes=2.0)
        self.assertIn(failed_leaf.id, {it["node_id"] for it in rep_fail["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"})

        # 4. Dead PID running handle is STILL caught immediately AND cascades ORPHAN_ACTIVE_TASK
        #    even when a sibling handle on the same node exited cleanly 1s ago!
        short = subprocess.Popen([sys.executable, "-c", "pass"])
        short.wait(timeout=5)
        dead_leaf = self.eng.add_node("Dead + Done Leaf", priority="P0")
        self.eng.claim_node(dead_leaf.id, "h-dead", "experiment", "dead worker", pid=short.pid)
        self.eng.upsert_handle(dead_leaf.id, "h-prev", "experiment", "prev ok", status="done", ref="exit=0")
        rep_dead = self.eng.audit_health(rearm_grace_minutes=2.0)
        self.assertIn(dead_leaf.id, {it["node_id"] for it in rep_dead["issues"] if it["code"] == "DEAD_PID_HANDLE"})
        self.assertIn(dead_leaf.id, {it["node_id"] for it in rep_dead["issues"] if it["code"] == "ORPHAN_ACTIVE_TASK"})

    def test_alert_fingerprint_normalizes_pid_and_decimal_hours_minutes(self) -> None:
        a1 = "[Task-Tree Watch Alert]\n- DEAD_PID_HANDLE (1): T-33:w(pid=13717)\n- Cadence: 12.1h >= 12.0h (45m)"
        a2 = "[Task-Tree Watch Alert]\n- DEAD_PID_HANDLE (1): T-33:w(pid=99881)\n- Cadence: 13.7h >= 12.0h (48.5m)"
        a3 = "[Task-Tree Watch Alert]\n- DEAD_PID_HANDLE (1): T-34:w(pid=99881)\n- Cadence: 13.7h >= 12.0h (48.5m)"
        self.assertEqual(TaskTreeEngine.alert_fingerprint(a1), TaskTreeEngine.alert_fingerprint(a2))
        self.assertNotEqual(TaskTreeEngine.alert_fingerprint(a1), TaskTreeEngine.alert_fingerprint(a3))

    def test_server_maybe_sync_throttles_when_mtime_unchanged(self) -> None:
        import urllib.request
        from http.server import ThreadingHTTPServer
        from task_tree.server import make_handler

        hits = self.root / "sync_hits.txt"
        cmd = f"python3 -c \"open({str(hits)!r}, 'a').write('1\\n')\""
        handler_cls = make_handler(self.store, sync_cmd=cmd, sync_interval_sec=0.12)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/api/tree"
            # First call triggers sync immediately
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.status, 200)
            # Immediate second call with unchanged mtime is throttled
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(len(hits.read_text(encoding="utf-8").splitlines()), 1)
            # After throttle interval elapses, sync fires even though tree.json mtime did NOT change
            time.sleep(0.15)
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(len(hits.read_text(encoding="utf-8").splitlines()), 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_claim_and_run_preserve_preempted_stack_and_sanitize_inline_label(self) -> None:
        base = self.eng.add_node("Suspended PR Radar", priority="P0")
        self.eng.push_focus(base.id, reason="watch PR")
        top = self.eng.add_node("Interrupt Audit", priority="P0")
        self.eng.push_focus(top.id, reason="audit")
        self.assertEqual(self.store.load().nodes[base.id].status, "preempted")

        # Background watcher re-claiming preempted frame must NOT clobber its preempted status
        self.eng.claim_node(base.id, "radar-1", "pr", "PR radar", pid=os.getpid())
        self.assertEqual(self.store.load().nodes[base.id].status, "preempted")
        rep = self.eng.audit_health()
        self.assertNotIn("STACK_SUSPENDED_STILL_IN_PROGRESS", {it["code"] for it in rep["issues"]})

        # Legacy corrupted suspended frame marked in_progress is auto-repaired by repair_health()
        doc = self.store.load()
        doc.nodes[base.id].status = "in_progress"
        self.store.save(doc)
        self.assertIn("STACK_SUSPENDED_STILL_IN_PROGRESS", {it["code"] for it in self.eng.audit_health()["issues"]})
        fixed = self.eng.repair_health()
        self.assertIn(base.id, fixed["fixed_suspended_frames"])
        self.assertEqual(self.store.load().nodes[base.id].status, "preempted")

        # Inline bash/python -c scripts never leak raw multiline script body into handle label
        rc = self.eng.run_managed_command(
            top.id, "inline-1", ["bash", "-c", "SECRET_TOKEN=abc\ntrue"], kind="experiment"
        )
        self.assertEqual(rc, 0)
        h = [x for x in self.store.load().nodes[top.id].async_handles if x.handle_id == "inline-1"][0]
        self.assertEqual(h.label, "bash -c <inline script>")
        self.assertNotIn("SECRET_TOKEN", h.label)

    def test_doctor_warns_done_parent_with_active_child(self) -> None:
        parent = self.eng.add_node("Done Parent", priority="P0")
        self.eng.complete_node(parent.id, evidence="finished")
        child = self.eng.add_node("Misparented Active Child", parent_id=parent.id, status="in_progress")
        rep = self.eng.audit_health()
        bad = [it for it in rep["issues"] if it["code"] == "DONE_PARENT_WITH_ACTIVE_CHILD"]
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0]["node_id"], child.id)
        self.assertEqual(bad[0]["parent_id"], parent.id)


if __name__ == "__main__":
    unittest.main()
