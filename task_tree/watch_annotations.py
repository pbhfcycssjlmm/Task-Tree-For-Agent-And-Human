# SPDX-License-Identifier: Apache-2.0
"""Zero-token local watcher that detects pending annotations, claims them, and wakes the agent."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .annotations import claim_annotation, list_annotations


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_pending(
    root: Path | str,
    *,
    api_base: str = "",
    page_path: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """Return `(pending_annotations, used_api)` with seamless offline fallback."""
    base = api_base.strip().rstrip("/")
    if base:
        params: dict[str, str] = {"status": "pending"}
        if page_path:
            params["path"] = page_path
        url = f"{base}/api/annotations?{urllib.parse.urlencode(params)}"
        try:
            res = _http_json(url, method="GET")
            return list(res.get("annotations") or []), True
        except (urllib.error.URLError, OSError, ValueError):
            pass
    return list_annotations(root, page_path=page_path or None, status="pending"), False


def _claim_one(
    root: Path | str,
    annotation_id: str,
    *,
    claimed_by: str,
    api_base: str = "",
) -> dict[str, Any] | None:
    base = api_base.strip().rstrip("/")
    if base:
        url = f"{base}/api/annotations/{urllib.parse.quote(annotation_id, safe='')}/claim"
        try:
            res = _http_json(url, method="POST", payload={"claimed_by": claimed_by})
            ann = res.get("annotation")
            if isinstance(ann, dict):
                return ann
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404, 409):
                return None
        except (urllib.error.URLError, OSError, ValueError):
            pass
    try:
        return claim_annotation(root, annotation_id, claimed_by=claimed_by)
    except (KeyError, ValueError):
        return None


def _run_hook(cmd: str, payload: dict[str, Any]) -> dict[str, Any]:
    raw_json = json.dumps(payload, ensure_ascii=False)
    env = dict(os.environ)
    env["TASKTREE_CLAIMED_ANNOTATIONS_JSON"] = raw_json
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            input=raw_json,
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip()[:1000],
            "stderr": proc.stderr.strip()[:1000],
        }
    except Exception as exc:
        return {"returncode": -1, "error": str(exc)}


def _matches_filters(
    item: dict[str, Any],
    *,
    page_prefix: str = "",
    exclude_page_prefix: str = "",
    target_node: str = "",
    target_conv: str = "",
) -> bool:
    path = str(item.get("page_path") or "").lstrip("/")
    if page_prefix:
        pref = page_prefix.lstrip("/")
        if not path.startswith(pref):
            return False
    if exclude_page_prefix:
        epref = exclude_page_prefix.lstrip("/")
        if path.startswith(epref):
            return False
    if target_node and str(item.get("target_node_id") or "") != target_node:
        return False
    if target_conv and str(item.get("target_conversation_id") or "") != target_conv:
        return False
    return True


def watch_once_or_poll(
    *,
    root: Path | str = ".",
    api_base: str = "",
    interval: float = 1.5,
    claim_by: str = "agent",
    max_seconds: float = 1800.0,
    on_pending_cmd: str = "",
    page_path: str = "",
    page_prefix: str = "",
    exclude_page_prefix: str = "",
    target_node: str = "",
    target_conv: str = "",
) -> dict[str, Any]:
    """Poll until matching pending annotations appear (claiming all) or `max_seconds` expires."""
    step = max(0.05, float(interval))
    deadline = time.monotonic() + max(0.0, float(max_seconds))

    while True:
        pending, used_api = _fetch_pending(root, api_base=api_base, page_path=page_path)
        matched = [
            item
            for item in pending
            if _matches_filters(
                item,
                page_prefix=page_prefix,
                exclude_page_prefix=exclude_page_prefix,
                target_node=target_node,
                target_conv=target_conv,
            )
        ]
        if matched:
            claimed: list[dict[str, Any]] = []
            for item in matched:
                aid = str(item.get("annotation_id") or "")
                if not aid:
                    continue
                res = _claim_one(root, aid, claimed_by=claim_by, api_base=api_base)
                if res is not None:
                    claimed.append(res)
            if claimed:
                out: dict[str, Any] = {
                    "claimed_by": claim_by,
                    "transport": "api" if used_api else "disk",
                    "count": len(claimed),
                    "annotations": claimed,
                }
                if on_pending_cmd.strip():
                    out["hook"] = _run_hook(on_pending_cmd.strip(), out)
                return {"triggered": True, "payload": out}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"triggered": False, "payload": None}
        time.sleep(min(step, remaining))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m task_tree.watch_annotations",
        description="0-Token local watcher for pending Task-Tree document annotations.",
    )
    ap.add_argument("--root", default=".", help="Workspace root or .tasktree directory")
    ap.add_argument("--api-base", default="", help="Optional Task-Tree server base URL (e.g. http://127.0.0.1:8787)")
    ap.add_argument("--interval", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    ap.add_argument("--claim-by", default="agent", help="Agent identifier recorded as claimed_by")
    ap.add_argument("--max-seconds", type=float, default=1800.0, help="Max wait seconds before timeout (default: 1800)")
    ap.add_argument("--on-pending-cmd", default="", help="Optional shell hook executed after claiming pending items")
    ap.add_argument("--page-path", default="", help="Optional exact page_path filter")
    ap.add_argument("--page-prefix", default="", help="Optional page_path prefix filter (e.g. series/)")
    ap.add_argument("--exclude-page-prefix", default="", help="Optional page_path prefix to ignore")
    ap.add_argument("--target-node", default="", help="Optional target_node_id filter")
    ap.add_argument("--target-conv", default="", help="Optional target_conversation_id filter")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    res = watch_once_or_poll(
        root=args.root,
        api_base=args.api_base,
        interval=args.interval,
        claim_by=args.claim_by,
        max_seconds=args.max_seconds,
        on_pending_cmd=args.on_pending_cmd,
        page_path=args.page_path,
        page_prefix=args.page_prefix,
        exclude_page_prefix=args.exclude_page_prefix,
        target_node=args.target_node,
        target_conv=args.target_conv,
    )
    if res["triggered"]:
        print("--- ANNOTATION_PENDING_CLAIMED ---", flush=True)
        print(json.dumps(res["payload"], indent=2, ensure_ascii=False), flush=True)
    else:
        print("WATCH_ANNOTATIONS_TIMEOUT", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
