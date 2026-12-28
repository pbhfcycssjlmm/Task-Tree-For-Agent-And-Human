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
    {"name": "tt_add", "description": "Add a task node to the tree.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "parent_id": {"type": "string"}, "priority": {"type": "string"}, "summary": {"type": "string"}, "acceptance_criteria": {"type": "array", "items": {"type": "string"}}}, "required": ["title"]}},
    {"name": "tt_push", "description": "Preempt active task (saving checkpoint) and push an urgent/new topic onto the Focus Stack.", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "reason": {"type": "string"}, "checkpoint_summary": {"type": "string"}, "checkpoint_next": {"type": "string"}}, "required": ["node_id"]}},
    {"name": "tt_pop", "description": "Pop top of Focus Stack and resume the previously preempted task.", "inputSchema": {"type": "object", "properties": {"note": {"type": "string"}}}},
    {"name": "tt_checkpoint", "description": "Save a recovery checkpoint snapshot on a task node.", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "summary": {"type": "string"}, "next_action": {"type": "string"}}, "required": ["node_id", "summary"]}},
    {"name": "tt_done", "description": "Complete a node with verifiable evidence (enforces completion gate if acceptance_criteria exist).", "inputSchema": {"type": "object", "properties": {"node_id": {"type": "string"}, "evidence": {"type": "string"}, "ref": {"type": "string"}}, "required": ["node_id"]}},
    {"name": "tt_inbox_ack", "description": "Acknowledge a human note from the Human Inbox after acting on it.", "inputSchema": {"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]}},
    {"name": "tt_dispatch", "description": "Plan conflict-free parallel task assignments across idle resources in a pool.", "inputSchema": {"type": "object", "properties": {"group": {"type": "string"}, "resources": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "tt_audit_status", "description": "Check self-audit cadence status, overdue reasons, and required checklist dimensions.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tt_audit_spawn", "description": "Create and focus-push a P0 self-audit checklist node.", "inputSchema": {"type": "object", "properties": {"parent_id": {"type": "string"}, "reason": {"type": "string"}}}},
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
            elif name == "tt_add":
                n = eng.add_node(args["title"], parent_id=args.get("parent_id"), priority=args.get("priority", "P1"), summary=args.get("summary", ""), acceptance_criteria=args.get("acceptance_criteria"))
                out = json.dumps(n.to_dict(), ensure_ascii=False)
            elif name == "tt_push":
                n = eng.push_focus(args["node_id"], reason=args.get("reason", ""), checkpoint_summary=args.get("checkpoint_summary", ""), checkpoint_next=args.get("checkpoint_next", ""))
                out = f"PUSHED_FOCUS: {n.id} ({n.title})"
            elif name == "tt_pop":
                restored = eng.pop_focus(note=args.get("note", ""))
                out = f"POPPED_FOCUS -> restored={restored or 'none'}"
            elif name == "tt_checkpoint":
                n = eng.save_checkpoint(args["node_id"], args["summary"], args.get("next_action", ""))
                out = f"CHECKPOINT_SAVED: {n.id}"
            elif name == "tt_done":
                n = eng.complete_node(args["node_id"], evidence=args.get("evidence", ""), ref=args.get("ref", ""))
                out = f"COMPLETED: {n.id} ({n.title})"
            elif name == "tt_inbox_ack":
                n = eng.ack_human_note(args["note_id"])
                out = f"ACKED_NOTE: {n.note_id}"
            elif name == "tt_dispatch":
                out = json.dumps(eng.plan_parallel_dispatch(group=args.get("group"), resources=args.get("resources")), indent=2, ensure_ascii=False)
            elif name == "tt_audit_status":
                out = json.dumps(eng.audit_status(), indent=2, ensure_ascii=False)
            elif name == "tt_audit_spawn":
                n = eng.spawn_audit(parent_id=args.get("parent_id"), reason=args.get("reason", ""))
                out = f"SPAWNED_AUDIT: {n.id} ({n.title})"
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
