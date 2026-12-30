# SPDX-License-Identifier: Apache-2.0
"""Unified 0-token single-process listener for annotations, cross-agent events & Human Inbox."""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .agents import AgentEventStore, AgentStore, resolve_doc_route, resolve_node_route
from .annotations import claim_annotation, list_annotations
from .store import TreeStore, claim_inbox_note_for_agent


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


def _send_heartbeat(root: Path | str, agent_id: str, *, api_base: str = "") -> None:
    pid = os.getpid()
    base = api_base.strip().rstrip("/")
    if base:
        url = f"{base}/api/agents/{urllib.parse.quote(agent_id, safe='')}/heartbeat"
        try:
            _http_json(url, method="POST", payload={"watcher_pid": pid})
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
        except (urllib.error.URLError, OSError, ValueError):
            pass
    try:
        AgentStore(root).heartbeat(agent_id, watcher_pid=pid)
    except (KeyError, OSError, ValueError):
        pass


def _resolve_doc_target(root: Path | str, page_path: str, *, api_base: str = "") -> str:
    base = api_base.strip().rstrip("/")
    if base:
        qs = urllib.parse.urlencode({"page_path": page_path})
        try:
            res = _http_json(f"{base}/api/agents/route?{qs}", method="GET")
            route = res.get("doc_route") or res.get("route") or {}
            return str(route.get("agent_id") or "")
        except (urllib.error.URLError, OSError, ValueError):
            pass
    return str(resolve_doc_route(root, page_path).get("agent_id") or "")


def _resolve_node_target(
    root: Path | str,
    node_id: str,
    nodes_map: dict[str, Any] | None,
    *,
    api_base: str = "",
) -> str:
    base = api_base.strip().rstrip("/")
    if base:
        qs = urllib.parse.urlencode({"node_id": node_id})
        try:
            res = _http_json(f"{base}/api/agents/route?{qs}", method="GET")
            route = res.get("node_route") or res.get("route") or {}
            return str(route.get("agent_id") or "")
        except (urllib.error.URLError, OSError, ValueError):
            pass
    return str(resolve_node_route(root, node_id, nodes_map).get("agent_id") or "")


def _poll_annotations(root: Path | str, agent_id: str, *, api_base: str = "") -> list[dict[str, Any]]:
    base = api_base.strip().rstrip("/")
    pending: list[dict[str, Any]] | None = None
    if base:
        try:
            res = _http_json(f"{base}/api/annotations?status=pending", method="GET")
            pending = list(res.get("annotations") or [])
        except (urllib.error.URLError, OSError, ValueError):
            pending = None
    if pending is None:
        pending = list_annotations(root, status="pending")

    claimed: list[dict[str, Any]] = []
    for ann in pending:
        target = str(ann.get("target_agent_id") or "").strip()
        if not target:
            target = _resolve_doc_target(root, str(ann.get("page_path") or ""), api_base=base)
        if target != agent_id:
            continue
        aid = str(ann.get("annotation_id") or "")
        if not aid:
            continue
        item: dict[str, Any] | None = None
        if base:
            url = f"{base}/api/annotations/{urllib.parse.quote(aid, safe='')}/claim"
            try:
                res = _http_json(url, method="POST", payload={"claimed_by": agent_id})
                if isinstance(res.get("annotation"), dict):
                    item = res["annotation"]
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 404, 409):
                    continue
            except (urllib.error.URLError, OSError, ValueError):
                item = None
        if item is None:
            try:
                item = claim_annotation(root, aid, claimed_by=agent_id)
            except (KeyError, ValueError):
                continue
        claimed.append(item)
    return claimed


def _poll_events(root: Path | str, agent_id: str, *, api_base: str = "") -> list[dict[str, Any]]:
    base = api_base.strip().rstrip("/")
    pending: list[dict[str, Any]] | None = None
    if base:
        qs = urllib.parse.urlencode({"status": "pending", "to_agent": agent_id})
        try:
            res = _http_json(f"{base}/api/agent-events?{qs}", method="GET")
            pending = list(res.get("events") or [])
        except (urllib.error.URLError, OSError, ValueError):
            pending = None
    if pending is None:
        pending = AgentEventStore(root).list(to_agent=agent_id, status="pending")

    claimed: list[dict[str, Any]] = []
    ev_store = AgentEventStore(root)
    for ev in pending:
        if str(ev.get("to_agent") or "").strip() != agent_id:
            continue
        eid = str(ev.get("event_id") or "")
        if not eid:
            continue
        item: dict[str, Any] | None = None
        if base:
            url = f"{base}/api/agent-events/{urllib.parse.quote(eid, safe='')}/claim"
            try:
                res = _http_json(url, method="POST", payload={"claimed_by": agent_id})
                if isinstance(res.get("event"), dict):
                    item = res["event"]
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 404, 409):
                    continue
            except (urllib.error.URLError, OSError, ValueError):
                item = None
        if item is None:
            try:
                item = ev_store.claim(eid, claimed_by=agent_id)
            except (KeyError, ValueError):
                continue
        claimed.append(item)
    return claimed


def _poll_inbox(root: Path | str | TreeStore, agent_id: str, *, api_base: str = "") -> list[dict[str, Any]]:
    base = api_base.strip().rstrip("/")
    notes: list[dict[str, Any]] | None = None
    nodes_map: dict[str, Any] | None = None
    if base:
        try:
            res = _http_json(f"{base}/api/tree", method="GET")
            tree = res.get("tree") or {}
            notes = list(tree.get("human_inbox") or [])
            nodes_map = dict(tree.get("nodes") or {})
        except (urllib.error.URLError, OSError, ValueError):
            notes = None
    if notes is None:
        store = root if isinstance(root, TreeStore) else TreeStore(root)
        if not store.exists():
            return []
        doc = store.load()
        notes = [n.__dict__.copy() for n in doc.human_inbox]
        nodes_map = doc.nodes

    claimed: list[dict[str, Any]] = []
    for note in notes:
        if note.get("acked") or str(note.get("routed_claimed_by") or "").strip():
            continue
        target = str(note.get("target_agent_id") or "").strip()
        if not target:
            target = _resolve_node_target(root, str(note.get("node_id") or ""), nodes_map, api_base=base)
        if target != agent_id:
            continue
        nid = str(note.get("note_id") or "")
        if not nid:
            continue
        item: dict[str, Any] | None = None
        if base:
            url = f"{base}/api/inbox/{urllib.parse.quote(nid, safe='')}/claim"
            try:
                res = _http_json(url, method="POST", payload={"agent_id": agent_id})
                if isinstance(res.get("note"), dict):
                    item = res["note"]
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 404, 409):
                    continue
            except (urllib.error.URLError, OSError, ValueError):
                item = None
        if item is None:
            try:
                claimed_note = claim_inbox_note_for_agent(root, nid, agent_id)
                item = dict(claimed_note.__dict__)
            except (KeyError, ValueError, FileNotFoundError):
                continue
        claimed.append(item)
    return claimed


def listen_for_agent(
    *,
    root: Path | str | TreeStore = ".",
    agent_id: str,
    api_base: str = "",
    interval: float = 1.5,
    max_seconds: float = 7200.0,
    include_inbox: bool = True,
    heartbeat_interval: float = 15.0,
) -> dict[str, Any]:
    """Poll annotations, cross-agent events & Human Inbox for `agent_id` at 0 LLM tokens."""
    aid = str(agent_id or "").strip()
    if not aid:
        raise ValueError("agent_id is required")
    step = max(0.05, float(interval))
    hb_step = max(1.0, float(heartbeat_interval))
    deadline = time.monotonic() + max(0.0, float(max_seconds))
    last_hb = 0.0

    while True:
        now_mono = time.monotonic()
        if last_hb == 0.0 or (now_mono - last_hb) >= hb_step:
            _send_heartbeat(root, aid, api_base=api_base)
            last_hb = now_mono

        anns = _poll_annotations(root, aid, api_base=api_base)
        evs = _poll_events(root, aid, api_base=api_base)
        inbox = _poll_inbox(root, aid, api_base=api_base) if include_inbox else []
        if anns or evs or inbox:
            return {
                "triggered": True,
                "payload": {
                    "agent_id": aid,
                    "annotations": anns,
                    "events": evs,
                    "inbox": inbox,
                },
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"triggered": False, "payload": None}
        time.sleep(min(step, remaining))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m task_tree.agent_listener",
        description="Unified 0-Token single-process listener for a managed Task-Tree Agent.",
    )
    ap.add_argument("--root", default=".", help="Workspace root or .tasktree directory")
    ap.add_argument("--id", dest="agent_id", required=True, help="Target agent_id to listen for")
    ap.add_argument("--api-base", default="", help="Optional Task-Tree server base URL")
    ap.add_argument("--interval", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    ap.add_argument("--max-seconds", type=float, default=7200.0, help="Max wait seconds before timeout (default: 7200)")
    ap.add_argument("--no-inbox", action="store_true", help="Disable Human Inbox channel monitoring")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    res = listen_for_agent(
        root=args.root,
        agent_id=args.agent_id,
        api_base=args.api_base,
        interval=args.interval,
        max_seconds=args.max_seconds,
        include_inbox=not args.no_inbox,
    )
    if res["triggered"]:
        print("--- AGENT_EVENTS_CLAIMED ---", flush=True)
        print(json.dumps(res["payload"], indent=2, ensure_ascii=False), flush=True)
    else:
        print("AGENT_LISTEN_TIMEOUT", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
