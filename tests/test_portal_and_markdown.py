# SPDX-License-Identifier: Apache-2.0
"""Tests for pluggable portal nav, extra docs mounts, Markdown renderer, Hub pages, and CSS isolation."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from task_tree.annotations import create_annotation, claim_annotation
from task_tree.cli import build_parser
from task_tree.server import export_static_html, make_handler
from task_tree.store import TreeStore

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_DIR = REPO_ROOT / "ui"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _http_get(url: str) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, headers, exc.read().decode("utf-8", errors="replace")


class TestPortalDisabled(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.store = TreeStore(self.tmp_root / "ws")
        self.store.init("Portal Disabled Test")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_portal_disabled_defaults_and_static_export(self) -> None:
        code, _, body = _http_get(f"{self.base}/api/portal")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"enabled": False, "tabs": []})

        code_hub, _, _ = _http_get(f"{self.base}/portal/frontier")
        self.assertEqual(code_hub, 404)

        code_st, _, st_body = _http_get(f"{self.base}/api/state")
        self.assertEqual(code_st, 200)
        self.assertIn("tree", json.loads(st_body))

        out_html = self.tmp_root / "snap.html"
        export_static_html(self.store, out_html)
        snap = out_html.read_text(encoding="utf-8")
        self.assertNotIn("/_tt/portal_nav.js", snap)
        self.assertNotIn("/_tt/portal_nav.css", snap)


class TestPortalMountsAndMarkdown(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.store = TreeStore(self.tmp_root / "ws")
        self.store.init("Portal Full Test")

        self.docs_dir = self.tmp_root / "docs"
        (self.docs_dir / "guides").mkdir(parents=True)
        self.md_sample = self.docs_dir / "guides" / "sample.md"
        self.md_sample.write_text(
            "# Architecture Overview\n\n"
            "See **bold**, `inline_code()`, and [Safe Link](/docs/guides/sample.md) "
            "plus [Blocked](javascript:alert(1)).\n\n"
            "## Performance Table\n\n"
            "| Metric | Value |\n"
            "| :--- | ---: |\n"
            "| Latency | 12.4 ms |\n\n"
            "> Key takeaway: zero disk mutation.\n\n"
            "- [x] Done item\n"
            "- [ ] Pending item\n\n"
            "```python\n"
            "def hello(x):\n"
            "    return x < 10\n"
            "```\n",
            encoding="utf-8",
        )

        self.extra_dir = self.tmp_root / "extra_results"
        self.extra_dir.mkdir(parents=True)
        self.mount_md = self.extra_dir / "survey.md"
        self.mount_md.write_text("# Mounted Survey\n\nHello from mounted dir.\n", encoding="utf-8")
        self.secret = self.tmp_root / "outside_secret.txt"
        self.secret.write_text("SECRET_OUTSIDE_MOUNT\n", encoding="utf-8")

        self.portal_cfg_path = self.tmp_root / "portal_nav.json"
        self.portal_cfg_path.write_text(
            json.dumps(
                {
                    "brand": "Demo Workbench",
                    "compact_paths": ["series/keynote-"],
                    "tabs": [
                        {"id": "tasks", "label": "Tasks", "href": "/"},
                        {
                            "id": "reports",
                            "label": "Reports",
                            "href": "/docs/guides/sample.md",
                            "show_annotation_badge": True,
                        },
                        {
                            "id": "frontier",
                            "label": "Frontier Hub",
                            "href": "/portal/frontier",
                            "kind": "hub",
                            "filter_tags": ["intel", "portal"],
                            "sections": [
                                {
                                    "title": "Mounted Surveys",
                                    "items": [
                                        {"title": "Survey", "href": "/docs/_mount/results/survey.md"}
                                    ],
                                }
                            ],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.store,
                docs_dir=self.docs_dir,
                extra_docs_dirs=[f"results={self.extra_dir}"],
                portal_config=self.portal_cfg_path,
                default_target_node="T-115",
            ),
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_api_portal_live_counts_and_hot_reload(self) -> None:
        code, headers, body = _http_get(f"{self.base}/api/portal")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        data = json.loads(body)
        self.assertTrue(data["enabled"])
        self.assertEqual(data["brand"], "Demo Workbench")
        self.assertEqual(data["compact_paths"], ["series/keynote-"])
        self.assertEqual(len(data["tabs"]), 3)
        self.assertEqual(data["annotation_counts"]["pending"], 0)

        a1 = create_annotation(self.store, page_path="guides/sample.md", comment="Clarify table")
        a2 = create_annotation(self.store, page_path="guides/sample.md", comment="Tighten intro")
        claim_annotation(self.store, a2["annotation_id"], claimed_by="agent-x")

        # Hot-reload portal JSON without restarting server
        cfg = json.loads(self.portal_cfg_path.read_text(encoding="utf-8"))
        cfg["brand"] = "Hot Reloaded Workbench"
        self.portal_cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        _, _, body2 = _http_get(f"{self.base}/api/portal")
        data2 = json.loads(body2)
        self.assertEqual(data2["brand"], "Hot Reloaded Workbench")
        self.assertEqual(data2["annotation_counts"]["pending"], 1)
        self.assertEqual(data2["annotation_counts"]["claimed"], 1)
        self.assertEqual(a1["status"], "pending")

    def test_markdown_rendering_raw_and_immutability(self) -> None:
        sha_before = _sha256(self.md_sample)
        code, headers, body = _http_get(f"{self.base}/docs/guides/sample.md")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertEqual(_sha256(self.md_sample), sha_before)

        # Rendered Markdown elements + safe XSS link sanitization
        self.assertIn('<h1 id="architecture-overview">', body)
        self.assertIn('class="tt-md-anchor"', body)
        self.assertIn("<table><thead><tr>", body)
        self.assertIn("<td>12.4 ms</td>".replace("<td>", '<td style="text-align:right">'), body)
        self.assertIn('<code class="language-python">', body)
        self.assertIn("return x &lt; 10", body)
        self.assertIn("<blockquote>", body)
        self.assertIn("<strong>bold</strong>", body)
        self.assertIn("<code>inline_code()</code>", body)
        self.assertIn('href="/docs/guides/sample.md"', body)
        self.assertNotIn("javascript:alert(1)", body)

        # In-memory injection of BOTH portal nav and annotator overlay
        self.assertIn('/_tt/portal_nav.css', body)
        self.assertIn('/_tt/portal_nav.js', body)
        self.assertIn('/_tt/doc_annotator.css', body)
        self.assertIn('/_tt/doc_annotator.js', body)
        self.assertIn('"page_path": "guides/sample.md"', body)

        # ?raw=1 returns original markdown bytes untouched
        r_code, r_headers, r_body = _http_get(f"{self.base}/docs/guides/sample.md?raw=1")
        self.assertEqual(r_code, 200)
        self.assertEqual(r_headers.get("cache-control"), "no-store")
        self.assertIn("text/markdown", r_headers.get("content-type", ""))
        self.assertEqual(r_body, self.md_sample.read_text(encoding="utf-8"))

    def test_extra_docs_mount_and_traversal_symlink_guards(self) -> None:
        sha_before = _sha256(self.mount_md)
        code, headers, body = _http_get(f"{self.base}/docs/_mount/results/survey.md")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertIn("Mounted Survey", body)
        self.assertIn('/_tt/portal_nav.js', body)
        self.assertIn('/_tt/doc_annotator.js', body)
        self.assertIn('"page_path": "_mount/results/survey.md"', body)
        self.assertEqual(_sha256(self.mount_md), sha_before)

        # Version API works on mounted path too
        v_code, _, v_body = _http_get(f"{self.base}/api/docs/version?path=_mount/results/survey.md")
        self.assertEqual(v_code, 200)
        v_data = json.loads(v_body)
        self.assertTrue(v_data["exists"])
        self.assertEqual(v_data["sha256"], sha_before)

        # Unknown mount returns 404
        u_code, _, _ = _http_get(f"{self.base}/docs/_mount/unknown/survey.md")
        self.assertEqual(u_code, 404)

        # Traversal rejected with 403
        t_code, _, t_body = _http_get(f"{self.base}/docs/_mount/results/%2e%2e/outside_secret.txt")
        self.assertEqual(t_code, 403)
        self.assertNotIn("SECRET_OUTSIDE_MOUNT", t_body)

        # Symlink escape inside mount rejected with 403
        sym = self.extra_dir / "leak.txt"
        sym.symlink_to(self.secret)
        s_code, _, s_body = _http_get(f"{self.base}/docs/_mount/results/leak.txt")
        self.assertEqual(s_code, 403)
        self.assertNotIn("SECRET_OUTSIDE_MOUNT", s_body)

    def test_hub_page_and_cli_flags(self) -> None:
        code, headers, body = _http_get(f"{self.base}/portal/frontier")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertIn("Frontier Hub", body)
        self.assertIn('id="tt-portal-hub-config"', body)
        self.assertIn('/_tt/portal_nav.css', body)
        self.assertIn('/_tt/portal_nav.js', body)

        # Non-hub tab or unknown tab returns 404
        c1, _, _ = _http_get(f"{self.base}/portal/tasks")
        self.assertEqual(c1, 404)
        c2, _, _ = _http_get(f"{self.base}/portal/does-not-exist")
        self.assertEqual(c2, 404)

        # Static portal assets served
        css_code, _, css_body = _http_get(f"{self.base}/_tt/portal_nav.css")
        self.assertEqual(css_code, 200)
        self.assertIn("#tt-portal-root", css_body)
        js_code, _, js_body = _http_get(f"{self.base}/_tt/portal_nav.js")
        self.assertEqual(js_code, 200)
        self.assertIn("__TT_PORTAL_INIT__", js_body)

        # CLI parser accepts --portal-config and repeatable --extra-docs-dir
        args = build_parser().parse_args(
            [
                "serve",
                "--portal-config",
                "/tmp/nav.json",
                "--extra-docs-dir",
                "results=/tmp/r",
                "--extra-docs-dir",
                "notes=/tmp/n",
            ]
        )
        self.assertEqual(args.portal_config, "/tmp/nav.json")
        self.assertEqual(args.extra_docs_dir, ["results=/tmp/r", "notes=/tmp/n"])

    def test_portal_nav_css_namespace_isolation(self) -> None:
        css = (UI_DIR / "portal_nav.css").read_text(encoding="utf-8")
        # Strip block comments and @keyframes bodies
        cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        cleaned = re.sub(r"@keyframes\s+tt-portal-[^{]+\{(?:[^{}]|\{[^{}]*\})*\}", "", cleaned, flags=re.S)
        # Extract every selector header before `{`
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
                    r"^(#tt-portal-|\.tt-portal-)",
                    f"Unscoped CSS selector leaked outside tt-portal-* namespace: {s!r}",
                )


if __name__ == "__main__":
    unittest.main()
