# SPDX-License-Identifier: Apache-2.0
"""Minimal zero-dependency stdio JSON-RPC 2.0 MCP server for Task-Tree."""
from __future__ import annotations

import json
import sys
from typing import Any

from . import __version__
from .engine import TaskTreeEngine
from .store import TreeStore

TOOLS = [
    {"name": "tt_resume", "description": "Compaction-proof resume packet: active lineage, preempted focus stack, running handles, and unread Human Inbox.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tt_tree", "description": "Render current hierarchical task tree with statuses and rollup progress.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tt_ready", "description": "Return up to N mutually independent ready leaf tasks (respecting depends_on, active handles, and exclusive:<group> tags).", "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}, "tag": {"type": "string"}}}},
    {"name": "tt_add", "description": "Add a task node to the tree (optionally with structured checklist items, metadata, or atomic claim handle).", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "parent_id": {"type": "string"}, "priority": {"type": "string"}, "summary": {"type": "string"}, "acceptance_criteria": {"type": "array", "items": {"type": "string"}}, "checklist": {"type": "array", "items": {"type": "string"}}, "claim_handle_id": {"type": "string"}, "claim_kind": {"type": "string"}, "claim_label": {"type": "string"}, "claim_ref": {"type": "string"}, "claim_pid": {"type": "integer"}, "claim_lease_minutes": {"type": "integer"}, "claim_heartbeat_file": {"type": "string"}}, "required": ["title"]}},
    {"name": "tt_check", "description": "Update a structured checklist item on a task node.", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "item_key": {"type": "string"}, "status": {"type": "string"}, "note": {"type": "string"}}, "required": ["node_id", "item_key", "status"]}},
    {"name": "tt_push", "description": "Preempt active task (saving its checkpoint) and push an urgent/new topic onto the Focus Stack.", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "reason": {"type": "string"}, "checkpoint_summary": {"type": "string"}, "checkpoint_next": {"type": "string"}, "target_next": {"type": "string"}}, "required": ["node_id"]}},
    {"name": "tt_pop", "description": "Pop top of Focus Stack and resume the previously preempted task.", "inputSchema": {"type": "object", "properties": {"note": {"type": "string"}}}},
    {"name": "tt_checkpoint", "description": "Save a recovery checkpoint snapshot on a task node.", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "summary": {"type": "string"}, "next_action": {"type": "string"}}, "required": ["node_id", "summary"]}},
    {"name": "tt_done", "description": "Complete a node with verifiable evidence (enforces checklist & completion criteria gates).", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "evidence": {"type": "string"}, "ref": {"type": "string"}, "auto_pop": {"type": "boolean"}}, "required": ["node_id"]}},
    {"name": "tt_claim", "description": "Atomically mark a node in_progress and attach/update a running async handle (supports OS PID, lease TTL, heartbeat file).", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "handle_id": {"type": "string"}, "kind": {"type": "string"}, "label": {"type": "string"}, "ref": {"type": "string"}, "pid": {"type": "integer"}, "lease_minutes": {"type": "integer"}, "heartbeat_file": {"type": "string"}}, "required": ["node_id", "handle_id", "label"]}},
    {"name": "tt_handle", "description": "Attach or update an async handle on a node (supports status, OS PID, lease TTL, heartbeat file).", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "handle_id": {"type": "string"}, "kind": {"type": "string"}, "label": {"type": "string"}, "status": {"type": "string"}, "ref": {"type": "string"}, "pid": {"type": "integer"}, "lease_minutes": {"type": "integer"}, "heartbeat_file": {"type": "string"}}, "required": ["node_id", "handle_id", "label"]}},
    {"name": "tt_doctor", "description": "Audit Task-Tree structural & OS/lease liveness health (dead PIDs, stale handles, orphan active leaves, stale stack frames, empty notes).", "inputSchema": {"type": "object", "properties": {"fix": {"type": "boolean"}, "max_handle_age_hours": {"type": "number"}, "default_lease_minutes": {"type": "number"}, "check_pids": {"type": "boolean"}, "orphan_minutes": {"type": "number"}}}},
    {"name": "tt_inbox_ack", "description": "Acknowledge a human note from the Human Inbox after acting on it.", "inputSchema": {"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]}},
]


def handle_rpc(store: TreeStore, req: dict[str, Any]) -> dict[str, Any] | None:
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") or {}
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "task-tree-mcp", "version": __version__}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        eng = TaskTreeEngine(store)
        try:
            if name == "tt_resume":
                out = eng.render_resume_markdown()
            elif name == "tt_tree":
                out = eng.render_ascii_tree()
            elif name == "tt_ready":
                out = json.dumps(eng.ready_batch(limit=int(args.get("limit") or 5), tag=args.get("tag")), indent=2, ensure_ascii=False)
            elif name == "tt_add":
                n = eng.add_node(
                    args["title"], parent_id=args.get("parent_id"), priority=args.get("priority", "P1"),
                    summary=args.get("summary", ""), acceptance_criteria=args.get("acceptance_criteria"),
                    checklist=args.get("checklist"), claim_handle_id=args.get("claim_handle_id"),
                    claim_kind=args.get("claim_kind", "experiment"), claim_label=args.get("claim_label", ""),
                    claim_ref=args.get("claim_ref", ""), claim_pid=args.get("claim_pid"),
                    claim_lease_minutes=args.get("claim_lease_minutes"), claim_heartbeat_file=args.get("claim_heartbeat_file"),
                )
                out = json.dumps(n.to_dict(), ensure_ascii=False)
            elif name == "tt_check":
                it = eng.update_check_item(args["node_id"], args["item_key"], status=args["status"], note=args.get("note", ""))
                out = f"CHECK_UPDATED: {args['node_id']}.{it.key}={it.status}"
            elif name == "tt_push":
                n = eng.push_focus(args["node_id"], reason=args.get("reason", ""), checkpoint_summary=args.get("checkpoint_summary", ""), checkpoint_next=args.get("checkpoint_next", ""), target_next=args.get("target_next", ""))
                out = f"PUSHED_FOCUS: {n.id} ({n.title})"
            elif name == "tt_pop":
                restored = eng.pop_focus(note=args.get("note", ""))
                out = f"POPPED_FOCUS -> restored={restored or 'none'}"
            elif name == "tt_checkpoint":
                n = eng.save_checkpoint(args["node_id"], args["summary"], args.get("next_action", ""))
                out = f"CHECKPOINT_SAVED: {n.id}"
            elif name == "tt_done":
                n = eng.complete_node(args["node_id"], evidence=args.get("evidence", ""), ref=args.get("ref", ""), auto_pop=bool(args.get("auto_pop", False)))
                out = f"COMPLETED: {n.id} ({n.title})"
            elif name == "tt_claim":
                n = eng.claim_node(
                    args["node_id"], args["handle_id"], args.get("kind", "experiment"), args["label"],
                    args.get("ref", ""), pid=args.get("pid"), lease_minutes=args.get("lease_minutes"),
                    heartbeat_file=args.get("heartbeat_file"),
                )
                out = f"CLAIMED: {n.id} ({args['handle_id']})"
            elif name == "tt_handle":
                h = eng.upsert_handle(
                    args["node_id"], args["handle_id"], args.get("kind", "experiment"), args["label"],
                    status=args.get("status", "running"), ref=args.get("ref", ""),
                    pid=args.get("pid"), lease_minutes=args.get("lease_minutes"),
                    heartbeat_file=args.get("heartbeat_file"),
                )
                out = f"HANDLE_UPDATED: {args['node_id']} ({h.handle_id}={h.status})"
            elif name == "tt_doctor":
                repaired = eng.repair_health() if args.get("fix") else None
                rep = eng.audit_health(
                    max_handle_age_hours=float(args["max_handle_age_hours"]) if args.get("max_handle_age_hours") is not None else None,
                    default_lease_minutes=float(args["default_lease_minutes"]) if args.get("default_lease_minutes") is not None else 45.0,
                    check_pids=bool(args["check_pids"]) if args.get("check_pids") is not None else True,
                    orphan_minutes=float(args["orphan_minutes"]) if args.get("orphan_minutes") is not None else 30.0,
                )
                if repaired is not None:
                    rep["repaired"] = repaired
                out = json.dumps(rep, indent=2, ensure_ascii=False)
            elif name == "tt_inbox_ack":
                n = eng.ack_human_note(args["note_id"])
                out = f"ACKED_NOTE: {n.note_id}"
            else:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
            return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": out}]}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio(store: TreeStore) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_rpc(store, req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
