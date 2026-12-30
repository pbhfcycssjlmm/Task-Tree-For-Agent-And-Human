# SPDX-License-Identifier: Apache-2.0
"""Tests for non-destructive docs overlay serving, annotations REST API, and 0-token watcher."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from task_tree.annotations import (
    apply_annotation,
    claim_annotation,
    compute_doc_version,
    create_annotation,
    list_annotations,
    resolve_annotation,
)
from task_tree.server import make_handler
from task_tree.store import TreeStore
from task_tree.watch_annotations import watch_once_or_poll

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


class TestAnnotationsAndDocsServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.store_root = self.tmp_root / "workspace"
        self.store_root.mkdir()
        self.store = TreeStore(self.store_root)
        self.store.init("Docs Annotator Test")

        self.docs_dir = self.tmp_root / "docs"
        (self.docs_dir / "series").mkdir(parents=True)
        self.sample_html = self.docs_dir / "series" / "index.html"
        self.sample_html.write_text(
            "<!doctype html>\n<html><head><title>Sample</title></head>\n"
            "<body><h1 id='intro'>Architecture Intro</h1><p>Zero-overhead inference path.</p></body></html>\n",
            encoding="utf-8",
        )
        self.sample_css = self.docs_dir / "series" / "style.css"
        self.sample_css.write_text("body { color: #111; }\n", encoding="utf-8")
        self.secret_file = self.tmp_root / "secret.txt"
        self.secret_file.write_text("TOP_SECRET_DO_NOT_SERVE\n", encoding="utf-8")

        self.srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.store,
                docs_dir=self.docs_dir,
                default_target_node="T-107",
                default_target_conv="conv-demo-01",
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

    def test_html_served_with_overlay_and_disk_untouched(self) -> None:
        sha_before = _sha256(self.sample_html)
        with urllib.request.urlopen(f"{self.base}/docs/series/index.html", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")

        # Disk file MUST remain byte-for-byte immutable
        self.assertEqual(_sha256(self.sample_html), sha_before)
        self.assertNotIn("tt-annotator-config", self.sample_html.read_text(encoding="utf-8"))

        # Response MUST contain overlay tags right before </body>
        self.assertIn('<link rel="stylesheet" href="/_tt/doc_annotator.css">', body)
        self.assertIn('<script src="/_tt/doc_annotator.js" defer></script>', body)
        m = re.search(r'<script id="tt-annotator-config" type="application/json">(.*?)</script>', body)
        self.assertIsNotNone(m)
        cfg = json.loads(m.group(1))
        self.assertEqual(cfg["page_path"], "series/index.html")
        self.assertEqual(cfg["default_target_node"], "T-107")
        self.assertEqual(cfg["default_target_conv"], "conv-demo-01")
        self.assertLess(body.index("doc_annotator.js"), body.index("</body>"))

        # Non-HTML static asset served cleanly without injection
        with urllib.request.urlopen(f"{self.base}/docs/series/style.css", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/css", resp.headers.get("Content-Type", ""))
            self.assertEqual(resp.read().decode("utf-8"), "body { color: #111; }\n")

        # Overlay assets served at /_tt/doc_annotator.{css,js}
        with urllib.request.urlopen(f"{self.base}/_tt/doc_annotator.css", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("#tt-ann-root", resp.read().decode("utf-8"))
        with urllib.request.urlopen(f"{self.base}/_tt/doc_annotator.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("__TT_ANNOTATOR_INIT__", resp.read().decode("utf-8"))

        # Directory index resolution: /docs/series/ resolves index.html with overlay
        with urllib.request.urlopen(f"{self.base}/docs/series/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("tt-annotator-config", resp.read().decode("utf-8"))

    def test_path_traversal_and_symlink_escape_rejected(self) -> None:
        # Encoded traversal and raw traversal
        for bad_url in (
            f"{self.base}/docs/%2e%2e/secret.txt",
            f"{self.base}/docs/series/%2e%2e/%2e%2e/secret.txt",
            f"{self.base}/api/docs/version?path=" + urllib.parse.quote("../secret.txt"),
        ):
            code, body = _http_json(bad_url)
            self.assertIn(code, (403, 404), f"Expected 403/404 for {bad_url}, got {code}: {body}")
            self.assertNotIn("TOP_SECRET_DO_NOT_SERVE", json.dumps(body))

        # Symlink pointing outside docs_dir must be rejected
        escape_link = self.docs_dir / "escape.txt"
        escape_link.symlink_to(self.secret_file)
        code, body = _http_json(f"{self.base}/docs/escape.txt")
        self.assertEqual(code, 403)
        self.assertNotIn("TOP_SECRET_DO_NOT_SERVE", json.dumps(body))

        # Missing query param on /api/docs/version returns 400
        code, _ = _http_json(f"{self.base}/api/docs/version")
        self.assertEqual(code, 400)

    def test_four_state_annotation_lifecycle_and_version_tracking(self) -> None:
        ver0_code, ver0 = _http_json(f"{self.base}/api/docs/version?path=series/index.html")
        self.assertEqual(ver0_code, 200)
        self.assertTrue(ver0["exists"])
        self.assertEqual(ver0["sha256"], _sha256(self.sample_html))
        self.assertEqual(ver0["counts"]["total"], 0)
        self.assertEqual(ver0["active_claims"], [])

        # 1. Create -> pending (context clamped to <= 120 chars, defaults populated)
        long_before = "B" * 200
        long_after = "A" * 200
        c_code, c_res = _http_json(
            f"{self.base}/api/annotations",
            method="POST",
            payload={
                "page_path": "/series/index.html",
                "selected_text": "Zero-overhead inference path.",
                "context_before": long_before,
                "context_after": long_after,
                "heading_anchor": "#intro · Architecture Intro",
                "comment": "Tighten wording here",
            },
        )
        self.assertEqual(c_code, 200)
        ann = c_res["annotation"]
        self.assertEqual(ann["annotation_id"], "ANN-0001")
        self.assertEqual(ann["page_path"], "series/index.html")
        self.assertEqual(ann["status"], "pending")
        self.assertEqual(ann["author"], "human")
        self.assertEqual(ann["target_node_id"], "T-107")
        self.assertEqual(ann["target_conversation_id"], "conv-demo-01")
        self.assertEqual(len(ann["context_before"]), 120)
        self.assertEqual(len(ann["context_after"]), 120)

        # List API
        l_code, l_res = _http_json(f"{self.base}/api/annotations?path=series/index.html")
        self.assertEqual(l_code, 200)
        self.assertEqual(len(l_res["annotations"]), 1)

        # 2. Claim -> claimed
        cl_code, cl_res = _http_json(
            f"{self.base}/api/annotations/ANN-0001/claim",
            method="POST",
            payload={"claimed_by": "editor-agent"},
        )
        self.assertEqual(cl_code, 200)
        self.assertEqual(cl_res["annotation"]["status"], "claimed")
        self.assertEqual(cl_res["annotation"]["claimed_by"], "editor-agent")
        self.assertTrue(cl_res["annotation"]["claimed_at"])

        _, ver1 = _http_json(f"{self.base}/api/docs/version?path=series/index.html")
        self.assertNotEqual(ver1["annotations_hash"], ver0["annotations_hash"])
        self.assertEqual(ver1["sha256"], ver0["sha256"])
        self.assertEqual(ver1["counts"]["claimed"], 1)
        self.assertEqual(len(ver1["active_claims"]), 1)
        self.assertEqual(ver1["active_claims"][0]["claimed_by"], "editor-agent")

        # 3. Edit disk file + Apply (auto-computes current disk sha256)
        self.sample_html.write_text(
            "<!doctype html>\n<html><head><title>Sample</title></head>\n"
            "<body><h1 id='intro'>Architecture Intro</h1><p>Zero-overhead fused inference path.</p></body></html>\n",
            encoding="utf-8",
        )
        new_disk_sha = _sha256(self.sample_html)
        ap_code, ap_res = _http_json(
            f"{self.base}/api/annotations/ANN-0001/apply",
            method="POST",
            payload={"summary": "Clarified fused inference wording", "applied_by": "editor-agent"},
        )
        self.assertEqual(ap_code, 200)
        self.assertEqual(ap_res["annotation"]["status"], "applied")
        self.assertEqual(ap_res["annotation"]["applied_summary"], "Clarified fused inference wording")
        self.assertEqual(ap_res["annotation"]["file_sha_at_apply"], new_disk_sha)

        _, ver2 = _http_json(f"{self.base}/api/docs/version?path=series/index.html")
        self.assertEqual(ver2["sha256"], new_disk_sha)
        self.assertNotEqual(ver2["sha256"], ver0["sha256"])
        self.assertEqual(ver2["counts"]["applied"], 1)
        self.assertEqual(ver2["latest_applied"]["applied_summary"], "Clarified fused inference wording")

        # 4. Resolve -> resolved
        rs_code, rs_res = _http_json(
            f"{self.base}/api/annotations/ANN-0001/resolve",
            method="POST",
            payload={},
        )
        self.assertEqual(rs_code, 200)
        self.assertEqual(rs_res["annotation"]["status"], "resolved")
        self.assertTrue(rs_res["annotation"]["resolved_at"])

        # Unknown annotation returns 404
        nf_code, _ = _http_json(
            f"{self.base}/api/annotations/ANN-9999/claim",
            method="POST",
            payload={"claimed_by": "agent"},
        )
        self.assertEqual(nf_code, 404)

    def test_watch_annotations_online_offline_and_timeout(self) -> None:
        # 1. Timeout when no pending annotations exist
        res_to = watch_once_or_poll(
            root=self.store_root,
            api_base=self.base,
            interval=0.05,
            claim_by="watcher-test",
            max_seconds=0.15,
        )
        self.assertFalse(res_to["triggered"])

        # 2. Online mode via CLI subprocess + --on-pending-cmd hook
        create_annotation(
            self.store,
            page_path="series/index.html",
            selected_text="Architecture Intro",
            comment="Polish title",
        )
        hook_marker = self.tmp_root / "hook_out.json"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "task_tree.watch_annotations",
                "--root",
                str(self.store_root),
                "--api-base",
                self.base,
                "--interval",
                "0.05",
                "--claim-by",
                "coordinator-bot",
                "--max-seconds",
                "5",
                "--on-pending-cmd",
                f"cat > {hook_marker}",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--- ANNOTATION_PENDING_CLAIMED ---", proc.stdout)
        json_part = proc.stdout.split("--- ANNOTATION_PENDING_CLAIMED ---", 1)[1].strip()
        parsed = json.loads(json_part)
        self.assertEqual(parsed["count"], 1)
        self.assertEqual(parsed["transport"], "api")
        self.assertEqual(parsed["annotations"][0]["status"], "claimed")
        self.assertEqual(parsed["annotations"][0]["claimed_by"], "coordinator-bot")
        self.assertTrue(hook_marker.is_file())
        hook_data = json.loads(hook_marker.read_text(encoding="utf-8"))
        self.assertEqual(hook_data["count"], 1)

        # 3. Offline disk fallback when API is unreachable
        a2 = create_annotation(
            self.store,
            page_path="series/index.html",
            comment="Offline fallback check",
        )
        res_off = watch_once_or_poll(
            root=self.store_root,
            api_base="http://127.0.0.1:1",
            interval=0.05,
            claim_by="offline-bot",
            max_seconds=2.0,
        )
        self.assertTrue(res_off["triggered"])
        self.assertEqual(res_off["payload"]["transport"], "disk")
        self.assertEqual(res_off["payload"]["annotations"][0]["annotation_id"], a2["annotation_id"])
        self.assertEqual(res_off["payload"]["annotations"][0]["status"], "claimed")
        self.assertEqual(res_off["payload"]["annotations"][0]["claimed_by"], "offline-bot")

        # Direct Python API helpers sanity check
        applied = apply_annotation(self.store, a2["annotation_id"], summary="Fixed", docs_dir=self.docs_dir)
        self.assertEqual(applied["status"], "applied")
        resolved = resolve_annotation(self.store, a2["annotation_id"])
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(len(list_annotations(self.store, status="resolved")), 1)
        ver = compute_doc_version(self.docs_dir, "series/index.html", self.store)
        self.assertEqual(ver["counts"]["resolved"], 1)

    def test_watch_annotations_prefix_and_target_filters(self) -> None:
        a_series = create_annotation(
            self.store,
            page_path="series/index.html",
            comment="Series edit",
            target_node_id="T-107",
            target_conversation_id="conv-editorial",
        )
        a_ref = create_annotation(
            self.store,
            page_path="references/deep_dive.md",
            comment="Ref edit",
            target_node_id="T-200",
            target_conversation_id="conv-other",
        )
        # Watcher scoped to --page-prefix series/ claims ONLY series/, leaving references/ pending
        res_series = watch_once_or_poll(
            root=self.store_root,
            api_base=self.base,
            interval=0.05,
            claim_by="editorial-direct",
            max_seconds=2.0,
            page_prefix="series/",
            target_conv="conv-editorial",
        )
        self.assertTrue(res_series["triggered"])
        claimed_ids = [a["annotation_id"] for a in res_series["payload"]["annotations"]]
        self.assertEqual(claimed_ids, [a_series["annotation_id"]])

        # Fallback watcher with --exclude-page-prefix series/ claims ONLY references/
        res_other = watch_once_or_poll(
            root=self.store_root,
            api_base=self.base,
            interval=0.05,
            claim_by="fallback-bot",
            max_seconds=2.0,
            exclude_page_prefix="series/",
        )
        self.assertTrue(res_other["triggered"])
        other_ids = [a["annotation_id"] for a in res_other["payload"]["annotations"]]
        self.assertEqual(other_ids, [a_ref["annotation_id"]])


if __name__ == "__main__":
    unittest.main()
