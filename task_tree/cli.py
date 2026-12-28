# SPDX-License-Identifier: Apache-2.0
"""CLI entrypoint (`tt`) for Task-Tree-For-Agent-And-Human."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .beads_adapter import export_beads_jsonl, import_beads_jsonl
from .engine import TaskTreeEngine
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
        eng.upsert_handle(args.node_id, args.handle_id, args.kind, args.label, status=args.status, ref=args.ref)
        print(f"Updated handle {args.handle_id} on {args.node_id}")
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
