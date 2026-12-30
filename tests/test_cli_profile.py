# SPDX-License-Identifier: Apache-2.0
"""Tests for optional zero-overhead JSONL profiling in task_tree.cli."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from task_tree.cli import main


class TestCliProfileTelemetry(unittest.TestCase):
    def test_profile_log_records_span_without_polluting_json_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            log_path = Path(td) / "tt_profile.jsonl"

            # 1) TASKTREE_PROFILE_LOG records init + doctor --json cleanly
            env = {
                "TASKTREE_PROFILE_LOG": str(log_path),
                "INFER_RSI_ACTOR_MODEL": "test-model-a",
            }
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("INFER_RSI_PROFILE_LOG", None)
                buf_init = io.StringIO()
                with redirect_stdout(buf_init):
                    rc1 = main(["--root", str(root), "init", "--project", "Demo"])
                self.assertEqual(rc1, 0)

                buf_json = io.StringIO()
                with redirect_stdout(buf_json):
                    rc2 = main(["--root", str(root), "doctor", "--json"])
                self.assertEqual(rc2, 0)
                parsed = json.loads(buf_json.getvalue())
                self.assertIn("error_count", parsed)
                self.assertTrue(parsed["ok"])

            # 2) Fallback to INFER_RSI_PROFILE_LOG also works
            with patch.dict(
                os.environ,
                {"INFER_RSI_PROFILE_LOG": str(log_path), "INFER_RSI_ACTOR_MODEL": "test-model-b"},
                clear=False,
            ):
                os.environ.pop("TASKTREE_PROFILE_LOG", None)
                buf_json2 = io.StringIO()
                with redirect_stdout(buf_json2):
                    rc3 = main(["--root", str(root), "doctor", "--json"])
                self.assertEqual(rc3, 0)
                json.loads(buf_json2.getvalue())

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            recs = [json.loads(line) for line in lines]
            self.assertEqual([r["tool_name"] for r in recs], ["task_tree", "task_tree", "task_tree"])
            self.assertEqual([r["subcommand"] for r in recs], ["init", "doctor", "doctor"])
            self.assertEqual([r["schema"] for r in recs], ["tool_kb_profile_v1"] * 3)
            self.assertEqual(recs[0]["actor_model"], "test-model-a")
            self.assertEqual(recs[2]["actor_model"], "test-model-b")
            self.assertTrue(all(r["exit_code"] == 0 and r["duration_ms"] >= 0.0 for r in recs))


if __name__ == "__main__":
    unittest.main()
