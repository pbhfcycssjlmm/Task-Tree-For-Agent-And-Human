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
    p.add_argument("--check-item", action="append", default=[], help="Structured checklist item 'key=label' or 'label' (repeatable)")
    p.add_argument("--depends-on", action="append", default=[])
    p.add_argument("--tag", action="append", default=[])
    p.add_argument("--meta", action="append", default=[], help="Generic metadata key=value (repeatable)")
    p.add_argument("--claim-handle-id", default=None, help="Atomically mark the new node in_progress and attach a running handle")
    p.add_argument("--claim-kind", default=None, help="Handle kind used with --claim-handle-id (default: experiment)")
    p.add_argument("--claim-label", default="", help="Handle label used with --claim-handle-id (default: node title)")
    p.add_argument("--claim-ref", default="", help="Optional handle ref used with --claim-handle-id")
    p.add_argument("--claim-pid", type=int, default=None, help="Optional OS PID bound to the claimed handle")
    p.add_argument("--claim-lease-minutes", type=int, default=None, help="Optional lease TTL in minutes for the claimed handle")
    p.add_argument("--claim-heartbeat-file", default=None, help="Optional heartbeat file path for the claimed handle")

    p = sub.add_parser("claim", help="Atomically mark a node in_progress and attach/update a running handle")
    p.add_argument("node_id")
    p.add_argument("--handle-id", required=True)
    p.add_argument("--kind", default="experiment")
    p.add_argument("--label", required=True)
    p.add_argument("--ref", default="")
    p.add_argument("--pid", type=int, default=None, help="Local OS PID for kernel-level liveness probing")
    p.add_argument("--lease-minutes", type=int, default=None, help="Lease TTL in minutes before handle is flagged stale")
    p.add_argument("--heartbeat-file", default=None, help="Heartbeat file path (JSON status or mtime) for liveness probing")
    p.add_argument("--meta", action="append", default=[], help="Generic metadata key=value (repeatable, e.g. model=...)")

    p = sub.add_parser("run", help="Run a command under automatic OS-PID handle tracking (done/failed in finally)")
    p.add_argument("node_id")
    p.add_argument("--handle-id", required=True)
    p.add_argument("--kind", default="experiment")
    p.add_argument("--label", default="")
    p.add_argument("--ref", default="")
    p.add_argument("--lease-minutes", type=int, default=None)
    p.add_argument("--heartbeat-file", default=None)
    p.add_argument("command", nargs="*", help="Command to execute (separate command flags with `--`)")

    p = sub.add_parser("check", help="Update a structured checklist item on a node")
    p.add_argument("node_id")
    p.add_argument("item_key")
    p.add_argument("--status", required=True, choices=["pending", "pass", "fixed", "deferred", "fail"])
    p.add_argument("--note", default="")

    p = sub.add_parser("ready", help="List mutually independent ready leaf tasks for external parallel execution")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--tag", default=None)
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("push", help="Preempt current focus (saving checkpoint) and focus node")
    p.add_argument("node_id")
    p.add_argument("--reason", default="")
    p.add_argument("--checkpoint", default="", help="Checkpoint summary saved on the PREEMPTED node")
    p.add_argument("--next", dest="next_action", default="", help="Resume next action saved on the PREEMPTED node")
    p.add_argument("--target-next", dest="target_next", default="", help="Initial next action saved on the NEWLY FOCUSED node")

    p = sub.add_parser("pop", help="Pop Focus Stack and resume previous suspended task")
    p.add_argument("--note", default="")

    p = sub.add_parser("checkpoint", help="Save a recovery checkpoint on a node")
    p.add_argument("node_id")
    p.add_argument("--summary", required=True)
    p.add_argument("--next", dest="next_action", default="")

    p = sub.add_parser("done", help="Mark node complete (enforces checklist & acceptance criteria gates)")
    p.add_argument("node_id")
    p.add_argument("--evidence", default="")
    p.add_argument("--ref", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--pop", action="store_true", dest="auto_pop", help="Also restore previous suspended focus frame")

    p = sub.add_parser("status", help="Update node status / blocked reason / priority / metadata")
    p.add_argument("node_id")
    p.add_argument("--status", default=None)
    p.add_argument("--priority", default=None)
    p.add_argument("--blocked-reason", default=None)
    p.add_argument("--meta", action="append", default=[], help="Generic metadata key=value (repeatable, e.g. model=...)")

    p = sub.add_parser("handle", help="Attach/update an external async handle (experiment/PR/cron)")
    p.add_argument("node_id")
    p.add_argument("--handle-id", required=True)
    p.add_argument("--kind", default="experiment")
    p.add_argument("--label", required=True)
    p.add_argument("--status", default="running")
    p.add_argument("--ref", default="")
    p.add_argument("--pid", type=int, default=None, help="Local OS PID for kernel-level liveness probing")
    p.add_argument("--lease-minutes", type=int, default=None, help="Lease TTL in minutes before handle is flagged stale")
    p.add_argument("--heartbeat-file", default=None, help="Heartbeat file path (JSON status or mtime) for liveness probing")
    p.add_argument("--meta", action="append", default=[], help="Generic metadata key=value (repeatable, e.g. model=...)")

    p = sub.add_parser("ext", help="Set/delete a namespaced extension payload rendered in the Live UI")
    p.add_argument("key", help="Extension namespace key")
    p.add_argument("--json", dest="payload_json", default="", help="JSON object or file path (empty with --delete removes it)")
    p.add_argument("--delete", action="store_true")

    p = sub.add_parser("inbox", help="List, add, or acknowledge Human Inbox notes")
    p.add_argument("--node", default="")
    p.add_argument("--text", default="")
    p.add_argument("--action", default="comment")
    p.add_argument("--ack", default="")
    p.add_argument("--unread", action="store_true", help="When listing, show only unread notes")

    p = sub.add_parser("doctor", help="Audit Task-Tree structural & OS/lease liveness health")
    p.add_argument("--fix", action="store_true", help="Auto-repair safe issues (prune terminal stack frames, empty acked notes & reap dead PIDs)")
    p.add_argument("--max-handle-age-hours", type=float, default=None, help="Legacy fallback handle age limit in hours (overrides --default-lease-minutes if set)")
    p.add_argument("--default-lease-minutes", type=float, default=45.0, help="Default lease TTL in minutes for handles without PID/heartbeat (default: 45)")
    p.add_argument("--no-check-pids", action="store_true", help="Skip OS os.kill(pid, 0) liveness probing")
    p.add_argument("--orphan-minutes", type=float, default=30.0)
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("watch", help="Block at 0 LLM tokens until inbox/liveness/extra alerts fire or max-seconds elapses")
    p.add_argument("--interval", type=float, default=30.0, help="Poll interval in seconds (default: 30)")
    p.add_argument("--max-seconds", type=float, default=1200.0, help="Max wait before printing WATCH_REARM (default: 1200)")
    p.add_argument("--extra-alert-cmd", default="", help="Optional external alert command whose non-empty stdout wakes the watcher")
    p.add_argument("--ignore-fingerprint", default="", help="Ignore alerts matching this 16-char SHA-256 fingerprint")
    p.add_argument("--default-lease-minutes", type=float, default=45.0)
    p.add_argument("--orphan-minutes", type=float, default=30.0)
    p.add_argument("--no-check-pids", action="store_true")

    p = sub.add_parser("resume", help="Print compaction-proof recovery summary (<600 tokens)")
    p.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("tree", help="Print ASCII task tree with rollup progress")

    p = sub.add_parser("export-html", help="Export zero-server single-file HTML snapshot")
    p.add_argument("-o", "--out", required=True)

    p = sub.add_parser("serve", help="Run live Human Web UI server (auto-refresh + Human Inbox + optional docs/portal)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--sync-cmd", default="", help="Optional extension sync command executed when tree.json changes")
    p.add_argument("--docs-dir", default="", help="Optional local docs directory mounted at /docs/ with non-destructive annotation overlay")
    p.add_argument("--extra-docs-dir", action="append", default=[], help="Optional read-only extra docs mount `name=path` exposed at /docs/_mount/<name>/ (repeatable)")
    p.add_argument("--portal-config", default="", help="Optional JSON path for unified pluggable topbar & Hub pages (live hot-reload)")
    p.add_argument("--default-target-node", default="", help="Default Task-Tree node ID attached to new document annotations")
    p.add_argument("--default-target-conv", default="", help="Default conversation ID attached to new document annotations")

    p = sub.add_parser("beads-import", help="Import from steveyegge/beads .beads/issues.jsonl")
    p.add_argument("jsonl")

    p = sub.add_parser("beads-export", help="Export to steveyegge/beads .beads/issues.jsonl")
    p.add_argument("jsonl")

    p = sub.add_parser("hook-emit", help="Run as a generic agent lifecycle hook adapter (SessionStart / PreInvocation)")
    p.add_argument("--event", default="", choices=["", "SessionStart", "PreInvocation"])
    p.add_argument("--extra-context-cmd", default="", help="Optional workspace extension command whose stdout is appended to injected context")

    sub.add_parser("mcp", help="Run stdio JSON-RPC 2.0 MCP server")
    return ap

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    run_tail: list[str] | None = None
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        head, tail = raw_argv[:sep], raw_argv[sep + 1:]
        idx = 0
        while idx < len(head):
            if head[idx] == "--root":
                idx += 2
            elif head[idx].startswith("--root=") or head[idx].startswith("-"):
                idx += 1
            else:
                break
        if idx < len(head) and head[idx] == "run":
            raw_argv = head
            run_tail = tail
    args = parser.parse_args(raw_argv)
    store = TreeStore(Path(args.root))
    if args.cmd == "init":
        store.init(args.project, args.description, force=args.force)
        print(f"Initialized task tree at {store.tree_path}")
        return 0
    eng = TaskTreeEngine(store)
    if args.cmd == "add":
        if not args.claim_handle_id and (
            args.claim_kind or args.claim_label or args.claim_ref
            or args.claim_pid is not None or args.claim_lease_minutes is not None or args.claim_heartbeat_file is not None
        ):
            parser.error("--claim-* options require --claim-handle-id")
        meta = dict(x.split("=", 1) for x in args.meta if "=" in x)
        n = eng.add_node(
            args.title, parent_id=args.parent, node_id=args.node_id, priority=args.priority,
            owner=args.owner, summary=args.summary, acceptance_criteria=args.criteria,
            checklist=args.check_item, depends_on=args.depends_on, tags=args.tag, metadata=meta,
            claim_handle_id=args.claim_handle_id, claim_kind=args.claim_kind or "experiment",
            claim_label=args.claim_label, claim_ref=args.claim_ref,
            claim_pid=args.claim_pid, claim_lease_minutes=args.claim_lease_minutes,
            claim_heartbeat_file=args.claim_heartbeat_file,
        )
        suffix = f" [claimed: {args.claim_handle_id}]" if args.claim_handle_id else ""
        print(f"Added {n.id}: {n.title}{suffix}")
    elif args.cmd == "claim":
        meta = dict(x.split("=", 1) for x in args.meta if "=" in x)
        n = eng.claim_node(
            args.node_id, args.handle_id, args.kind, args.label, args.ref,
            pid=args.pid, lease_minutes=args.lease_minutes, heartbeat_file=args.heartbeat_file,
            metadata=meta or None,
        )
        print(f"Claimed {n.id} -> in_progress with handle {args.handle_id}")
    elif args.cmd == "run":
        cmd = list(run_tail) if run_tail is not None else list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("tt run requires a command (e.g. `tt run T-1 --handle-id job-1 -- echo hi`)")
        return eng.run_managed_command(
            args.node_id,
            args.handle_id,
            cmd,
            kind=args.kind,
            label=args.label,
            ref=args.ref,
            lease_minutes=args.lease_minutes,
            heartbeat_file=args.heartbeat_file,
        )
    elif args.cmd == "check":
        it = eng.update_check_item(args.node_id, args.item_key, status=args.status, note=args.note)
        print(f"Checked {args.node_id}.{it.key} -> {it.status}")
    elif args.cmd == "ready":
        items = eng.ready_batch(limit=args.limit, tag=args.tag)
        if args.as_json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            for it in items:
                print(f"- [{it['priority']}] {it['id']} {it['title']} tags={it['tags']}")
    elif args.cmd == "push":
        n = eng.push_focus(
            args.node_id,
            reason=args.reason,
            checkpoint_summary=args.checkpoint,
            checkpoint_next=args.next_action,
            target_next=args.target_next,
        )
        print(f"Focus -> {n.id}: {n.title}")
    elif args.cmd == "pop":
        restored = eng.pop_focus(note=args.note)
        print(f"Restored focus -> {restored or 'none'}")
    elif args.cmd == "checkpoint":
        eng.save_checkpoint(args.node_id, args.summary, args.next_action)
        print(f"Checkpoint saved on {args.node_id}")
    elif args.cmd == "done":
        eng.complete_node(args.node_id, evidence=args.evidence, ref=args.ref, force=args.force, auto_pop=args.auto_pop)
        print(f"Completed {args.node_id}")
    elif args.cmd == "status":
        meta = dict(x.split("=", 1) for x in args.meta if "=" in x)
        eng.update_node(
            args.node_id, status=args.status, priority=args.priority,
            blocked_reason=args.blocked_reason, metadata=meta or None,
        )
        print(f"Updated {args.node_id}")
    elif args.cmd == "handle":
        eng.upsert_handle(
            args.node_id, args.handle_id, args.kind, args.label, status=args.status, ref=args.ref,
            pid=args.pid, lease_minutes=args.lease_minutes, heartbeat_file=args.heartbeat_file,
        )
        print(f"Updated handle {args.handle_id} on {args.node_id}")
    elif args.cmd == "ext":
        if args.delete:
            eng.set_extension(args.key, None)
            print(f"Removed extension {args.key}")
        else:
            raw = Path(args.payload_json).read_text(encoding="utf-8") if Path(args.payload_json).exists() else args.payload_json
            eng.set_extension(args.key, json.loads(raw))
            print(f"Updated extension {args.key}")
    elif args.cmd == "inbox":
        if args.ack:
            eng.ack_human_note(args.ack)
            print(f"Acked {args.ack}")
        elif args.text.strip():
            note = eng.add_human_note(args.node, args.text, action=args.action)
            print(f"Added Human Inbox note {note.note_id}")
        else:
            notes = eng.list_human_notes(unread_only=args.unread)
            if not notes:
                print("Human Inbox is empty.")
            else:
                for n in notes:
                    st = "acked" if n.acked else "UNREAD"
                    print(f"- [{n.note_id}] ({st}, {n.action}) on {n.node_id or 'ROOT'}: {n.text}")
    elif args.cmd == "doctor":
        repaired = eng.repair_health() if args.fix else None
        rep = eng.audit_health(
            max_handle_age_hours=args.max_handle_age_hours,
            orphan_minutes=args.orphan_minutes,
            default_lease_minutes=args.default_lease_minutes,
            check_pids=not args.no_check_pids,
        )
        if repaired is not None:
            rep["repaired"] = repaired
        if args.as_json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(f"Task-Tree Doctor: ok={rep['ok']} errors={rep['error_count']} warnings={rep['warning_count']}")
            for it in rep["issues"]:
                print(f"  [{it['severity'].upper()}] {it['code']}: {it['message']}")
        return 0 if rep["ok"] else 1
    elif args.cmd == "watch":
        res = eng.watch_alerts(
            interval=args.interval,
            max_seconds=args.max_seconds,
            extra_alert_cmd=args.extra_alert_cmd,
            ignore_fingerprint=args.ignore_fingerprint,
            default_lease_minutes=args.default_lease_minutes,
            orphan_minutes=args.orphan_minutes,
            check_pids=not args.no_check_pids,
        )
        if res["triggered"]:
            print(res["text"], flush=True)
            print(f"FINGERPRINT={res['fingerprint']}", flush=True)
        else:
            print("WATCH_REARM", flush=True)
        return 0
    elif args.cmd == "resume":
        print(json.dumps(eng.build_resume_packet(), indent=2, ensure_ascii=False) if args.as_json else eng.render_resume_markdown())
    elif args.cmd == "tree":
        print(eng.render_ascii_tree())
    elif args.cmd == "export-html":
        out = export_static_html(store, args.out)
        print(f"Exported standalone HTML snapshot -> {out}")
    elif args.cmd == "serve":
        run_server(
            store,
            host=args.host,
            port=args.port,
            sync_cmd=args.sync_cmd,
            docs_dir=args.docs_dir,
            extra_docs_dirs=args.extra_docs_dir,
            portal_config=args.portal_config,
            default_target_node=args.default_target_node,
            default_target_conv=args.default_target_conv,
        )
    elif args.cmd == "beads-import":
        print(f"Imported {import_beads_jsonl(store, args.jsonl)} issues from {args.jsonl}")
    elif args.cmd == "beads-export":
        print(f"Exported {export_beads_jsonl(store, args.jsonl)} nodes to {args.jsonl}")
    elif args.cmd == "hook-emit":
        return run_hook_cli(store, args.event, extra_context_cmd=args.extra_context_cmd)
    elif args.cmd == "mcp":
        serve_stdio(store)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
