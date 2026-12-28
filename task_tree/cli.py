# SPDX-License-Identifier: Apache-2.0
"""CLI entrypoint (`tt`) for Task-Tree-For-Agent-And-Human."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .beads_adapter import export_beads_jsonl, import_beads_jsonl
from .engine import TaskTreeEngine
from .hooks_adapter import run_hook_cli
from .mcp_server import serve_stdio
from .server import export_static_html, run_server
from .store import TreeStore


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tt", description="Task-Tree-For-Agent-And-Human CLI")
    ap.add_argument("--root", default=".", help="Workspace root or .tasktree path (default: .)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="Initialize a new .tasktree/tree.json")
    p.add_argument("--project", required=True)
    p.add_argument("--description", default="")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("add", help="Add a task node")
    p.add_argument("title")
    p.add_argument("--id", dest="node_id", default=None)
    p.add_argument("--parent", default=None)
    p.add_argument("--priority", default="P1", choices=["P0", "P1", "P2", "P3"])
    p.add_argument("--owner", default="agent", choices=["agent", "human", "shared"])
    p.add_argument("--summary", default="")
    p.add_argument("--criteria", action="append", default=[])
    p.add_argument("--depends-on", action="append", default=[])
    p.add_argument("--tag", action="append", default=[])

    p = sub.add_parser("push", help="Preempt current focus (saving checkpoint) and focus node")
    p.add_argument("node_id")
    p.add_argument("--reason", default="")
    p.add_argument("--checkpoint", default="")
    p.add_argument("--next", dest="next_action", default="")

    p = sub.add_parser("pop", help="Pop Focus Stack and resume previous suspended task")
    p.add_argument("--note", default="")

    p = sub.add_parser("checkpoint", help="Save a recovery checkpoint on a node")
    p.add_argument("node_id")
    p.add_argument("--summary", required=True)
    p.add_argument("--next", dest="next_action", default="")

    p = sub.add_parser("done", help="Mark node complete (requires --evidence if criteria exist)")
    p.add_argument("node_id")
    p.add_argument("--evidence", default="")
    p.add_argument("--ref", default="")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("status", help="Update node status / blocked reason / priority")
    p.add_argument("node_id")
    p.add_argument("--status", default=None)
    p.add_argument("--priority", default=None)
    p.add_argument("--blocked-reason", default=None)

    p = sub.add_parser("handle", help="Attach/update an external async handle (experiment/PR/cron)")
    p.add_argument("node_id")
    p.add_argument("--handle-id", required=True)
    p.add_argument("--kind", default="experiment")
    p.add_argument("--label", required=True)
    p.add_argument("--status", default="running")
    p.add_argument("--ref", default="")
    p.add_argument("--resource", default="", help="Optional execution slot/machine id (enforces conflict & exclusion guards)")

    p = sub.add_parser("resource", help="Manage parallel execution slots (idle/excluded/maintenance)")
    rsub = p.add_subparsers(dest="res_cmd", required=True)
    rs = rsub.add_parser("set", help="Register or update a resource slot")
    rs.add_argument("resource_id")
    rs.add_argument("--group", default="default")
    rs.add_argument("--status", default="idle", choices=["idle", "excluded", "maintenance"])
    rs.add_argument("--note", default="")
    rsub.add_parser("list", help="Show live resource pool and active leases")

    p = sub.add_parser("dispatch", help="Plan conflict-free parallel task assignments across idle resources")
    p.add_argument("--group", default=None)
    p.add_argument("--resources", default="", help="Comma-separated idle resource IDs")
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("audit", help="Configure, check, spawn, or complete periodic self-audit gates")
    asub = p.add_subparsers(dest="audit_cmd", required=True)
    ac = asub.add_parser("configure", help="Configure recurring self-audit cadence & dimensions")
    ac.add_argument("--name", default="Periodic Self-Audit")
    ac.add_argument("--every-n-done", type=int, default=5)
    ac.add_argument("--every-hours", type=float, default=12.0)
    ac.add_argument("--dim", action="append", default=[], help="Required checklist dimension (repeatable)")
    ac.add_argument("--required-command", default="")
    ac.add_argument("--disable", action="store_true")
    asub.add_parser("status", help="Show self-audit cadence status & overdue alert")
    asp = asub.add_parser("spawn", help="Create & focus-push a P0 self-audit checklist node")
    asp.add_argument("--parent", default=None)
    asp.add_argument("--reason", default="")
    acp = asub.add_parser("complete", help="Close self-audit node after validating EVERY required dimension")
    acp.add_argument("node_id")
    acp.add_argument("--checks-json", required=True, help="JSON object or path to JSON file mapping dim -> {status, finding}")
    acp.add_argument("--report", default="")
    acp.add_argument("--summary", default="")
    acp.add_argument("--verdict", default="PASS")

    p = sub.add_parser("hook-emit", help="Run as an Antigravity hooks.json command adapter (reads stdin JSON)")
    p.add_argument("--event", default="", choices=["", "SessionStart", "PreInvocation", "PreToolUse"])

    p = sub.add_parser("inbox", help="Add or acknowledge Human Inbox notes")
    p.add_argument("--node", default="")
    p.add_argument("--text", default="")
    p.add_argument("--action", default="comment")
    p.add_argument("--ack", default="")

    p = sub.add_parser("resume", help="Print compaction-proof recovery summary (<600 tokens)")
    p.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("tree", help="Print ASCII task tree with rollup progress")

    p = sub.add_parser("export-html", help="Export zero-server single-file HTML snapshot")
    p.add_argument("-o", "--out", required=True)

    p = sub.add_parser("serve", help="Run live Human Web UI server (auto-refresh + Human Inbox)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)

    p = sub.add_parser("beads-import", help="Import from steveyegge/beads .beads/issues.jsonl")
    p.add_argument("jsonl")

    p = sub.add_parser("beads-export", help="Export to steveyegge/beads .beads/issues.jsonl")
    p.add_argument("jsonl")

    sub.add_parser("mcp", help="Run stdio JSON-RPC 2.0 MCP server")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = TreeStore(Path(args.root))
    if args.cmd == "init":
        store.init(args.project, args.description, force=args.force)
        print(f"Initialized task tree at {store.tree_path}")
        return 0
    eng = TaskTreeEngine(store)
    if args.cmd == "add":
        n = eng.add_node(args.title, parent_id=args.parent, node_id=args.node_id, priority=args.priority, owner=args.owner, summary=args.summary, acceptance_criteria=args.criteria, depends_on=args.depends_on, tags=args.tag)
        print(f"Added {n.id}: {n.title}")
    elif args.cmd == "push":
        n = eng.push_focus(args.node_id, reason=args.reason, checkpoint_summary=args.checkpoint, checkpoint_next=args.next_action)
        print(f"Focus -> {n.id}: {n.title}")
    elif args.cmd == "pop":
        restored = eng.pop_focus(note=args.note)
        print(f"Restored focus -> {restored or 'none'}")
    elif args.cmd == "checkpoint":
        eng.save_checkpoint(args.node_id, args.summary, args.next_action)
        print(f"Checkpoint saved on {args.node_id}")
    elif args.cmd == "done":
        eng.complete_node(args.node_id, evidence=args.evidence, ref=args.ref, force=args.force)
        print(f"Completed {args.node_id}")
    elif args.cmd == "status":
        eng.update_node(args.node_id, status=args.status, priority=args.priority, blocked_reason=args.blocked_reason)
        print(f"Updated {args.node_id}")
    elif args.cmd == "handle":
        eng.upsert_handle(args.node_id, args.handle_id, args.kind, args.label, status=args.status, ref=args.ref, resource=args.resource)
        print(f"Updated handle {args.handle_id} on {args.node_id}")
    elif args.cmd == "resource":
        if args.res_cmd == "set":
            s = eng.set_resource(args.resource_id, group=args.group, status=args.status, note=args.note)
            print(f"Resource {s.resource_id} [{s.group}] -> {s.status}")
        else:
            print(json.dumps(eng.resource_snapshot(), indent=2, ensure_ascii=False))
    elif args.cmd == "dispatch":
        res_list = [x.strip() for x in args.resources.split(",") if x.strip()] if args.resources else None
        plan = eng.plan_parallel_dispatch(group=args.group, resources=res_list)
        if args.as_json:
            print(json.dumps(plan, indent=2, ensure_ascii=False))
        else:
            print(f"Parallel Dispatch Plan (group={plan['group']}, idle={len(plan['idle_resources'])}, ready_leaves={plan['ready_leaf_count']}):")
            for a in plan["assignments"]:
                print(f"  - {a['resource_id']} [{a['group']}] <- [{a['priority']}] {a['node_id']} {a['title']}")
    elif args.cmd == "audit":
        if args.audit_cmd == "configure":
            pol = eng.configure_audit(name=args.name, every_n_done=args.every_n_done, every_hours=args.every_hours, dimensions=args.dim, required_command=args.required_command, enabled=not args.disable)
            print(f"Configured audit policy: {pol.name} (every {pol.every_n_done} tasks / {pol.every_hours}h, {len(pol.dimensions)} dims)")
        elif args.audit_cmd == "status":
            print(json.dumps(eng.audit_status(), indent=2, ensure_ascii=False))
        elif args.audit_cmd == "spawn":
            n = eng.spawn_audit(parent_id=args.parent, reason=args.reason)
            print(f"Spawned & focused self-audit -> {n.id}: {n.title}")
        elif args.audit_cmd == "complete":
            raw_c = Path(args.checks_json).read_text(encoding="utf-8") if Path(args.checks_json).exists() else args.checks_json
            rec = eng.complete_audit(args.node_id, checks=json.loads(raw_c), report_path=args.report, summary=args.summary, verdict=args.verdict)
            print(f"Completed self-audit {rec.audit_id} on {args.node_id} ({rec.verdict}, {len(rec.checks)} dims)")
    elif args.cmd == "hook-emit":
        return run_hook_cli(store, args.event)
    elif args.cmd == "inbox":
        if args.ack:
            eng.ack_human_note(args.ack)
            print(f"Acked {args.ack}")
        else:
            note = eng.add_human_note(args.node, args.text, action=args.action)
            print(f"Added Human Inbox note {note.note_id}")
    elif args.cmd == "resume":
        print(json.dumps(eng.build_resume_packet(), indent=2, ensure_ascii=False) if args.as_json else eng.render_resume_markdown())
    elif args.cmd == "tree":
        print(eng.render_ascii_tree())
    elif args.cmd == "export-html":
        out = export_static_html(store, args.out)
        print(f"Exported standalone HTML snapshot -> {out}")
    elif args.cmd == "serve":
        run_server(store, host=args.host, port=args.port)
    elif args.cmd == "beads-import":
        print(f"Imported {import_beads_jsonl(store, args.jsonl)} issues from {args.jsonl}")
    elif args.cmd == "beads-export":
        print(f"Exported {export_beads_jsonl(store, args.jsonl)} nodes to {args.jsonl}")
    elif args.cmd == "mcp":
        serve_stdio(store)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
