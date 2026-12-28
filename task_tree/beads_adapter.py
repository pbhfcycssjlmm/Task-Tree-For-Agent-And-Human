# SPDX-License-Identifier: Apache-2.0
"""Bidirectional interoperability adapter for `steveyegge/beads` (.beads/issues.jsonl)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import TaskNode, utc_now
from .store import TreeStore

_BEADS_TO_TT_STATUS = {
    "open": "pending",
    "in_progress": "in_progress",
    "blocked": "blocked",
    "closed": "done",
    "deferred": "paused",
}
_TT_TO_BEADS_STATUS = {
    "pending": "open",
    "in_progress": "in_progress",
    "preempted": "in_progress",
    "blocked": "blocked",
    "paused": "deferred",
    "done": "closed",
    "cancelled": "closed",
}
_BEADS_TO_TT_PRIO = {0: "P0", 1: "P1", 2: "P2", 3: "P3", 4: "P3"}
_TT_TO_BEADS_PRIO = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def import_beads_jsonl(store: TreeStore, jsonl_path: Path | str) -> int:
    """Import issues and parent/dependency edges from a `.beads/issues.jsonl` file."""
    src = Path(jsonl_path)
    doc = store.load()
    records: list[dict[str, Any]] = []
    for line in src.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))

    imported = 0
    for rec in records:
        nid = str(rec.get("id") or f"T-{doc.next_seq}")
        parent_id = rec.get("parent") or rec.get("parent_id")
        deps: list[str] = []
        for dep in rec.get("dependencies", []) or []:
            if isinstance(dep, dict):
                dtype = str(dep.get("type", "blocks"))
                target = str(dep.get("depends_on_id") or dep.get("id") or "")
                if dtype == "parent-child" and target and not parent_id:
                    parent_id = target
                elif target:
                    deps.append(target)
            elif isinstance(dep, str):
                deps.append(dep)
        prio_raw = rec.get("priority", 1)
        prio = prio_raw if str(prio_raw) in _TT_TO_BEADS_PRIO else _BEADS_TO_TT_PRIO.get(int(prio_raw), "P1")
        st = _BEADS_TO_TT_STATUS.get(str(rec.get("status", "open")).lower(), "pending")
        doc.nodes[nid] = TaskNode(
            id=nid,
            title=str(rec.get("title") or nid),
            parent_id=str(parent_id) if parent_id else None,
            status=st,
            priority=str(prio),
            owner=str(rec.get("assignee") or "agent"),
            summary=str(rec.get("description") or ""),
            depends_on=deps,
            tags=[str(x) for x in (rec.get("labels") or [])],
            created_at=str(rec.get("created_at") or utc_now()),
            updated_at=str(rec.get("updated_at") or utc_now()),
        )
        imported += 1

    # Drop dangling parent refs gracefully
    for node in doc.nodes.values():
        if node.parent_id and node.parent_id not in doc.nodes:
            node.parent_id = None
    store.save(doc, event={"type": "beads_import", "source": str(src.name), "count": imported})
    return imported


def export_beads_jsonl(store: TreeStore, jsonl_path: Path | str) -> int:
    """Export current Task-Tree nodes into `.beads/issues.jsonl`-compatible JSONL."""
    doc = store.load()
    dst = Path(jsonl_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for nid in sorted(doc.nodes):
        n = doc.nodes[nid]
        deps: list[dict[str, str]] = []
        if n.parent_id:
            deps.append({"type": "parent-child", "depends_on_id": n.parent_id})
        for d in n.depends_on:
            deps.append({"type": "blocks", "depends_on_id": d})
        rec = {
            "id": n.id,
            "title": n.title,
            "description": n.summary,
            "status": _TT_TO_BEADS_STATUS.get(n.status, "open"),
            "priority": _TT_TO_BEADS_PRIO.get(n.priority, 1),
            "issue_type": "epic" if any(c.parent_id == n.id for c in doc.nodes.values()) else "task",
            "assignee": n.owner,
            "labels": list(n.tags),
            "dependencies": deps,
            "created_at": n.created_at,
            "updated_at": n.updated_at,
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
    dst.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)
