# SPDX-License-Identifier: Apache-2.0
"""Task-Tree engine: hierarchy ops, Focus/Interrupt preemption stack, checklist gates & resume."""
from __future__ import annotations

import datetime as dt
from typing import Any

from .models import (
    AsyncHandle,
    CheckItem,
    Checkpoint,
    EvidenceItem,
    FocusFrame,
    HumanNote,
    TERMINAL_STATUSES,
    TaskNode,
    VALID_CHECK_STATUSES,
    VALID_INBOX_ACTIONS,
    VALID_PRIORITIES,
    VALID_STATUSES,
    utc_now,
)
from .store import TreeDoc, TreeStore


class TaskTreeEngine:
    """High-level operations on a persistent Agent + Human Task Tree."""

    def __init__(self, store: TreeStore) -> None:
        self.store = store

    # --- Node queries & validation -----------------------------------------

    @staticmethod
    def children_of(doc: TreeDoc, parent_id: str | None) -> list[TaskNode]:
        prio_ord = {p: i for i, p in enumerate(VALID_PRIORITIES)}
        kids = [n for n in doc.nodes.values() if n.parent_id == parent_id]
        kids.sort(key=lambda n: (prio_ord.get(n.priority, 9), n.created_at, n.id))
        return kids

    @staticmethod
    def lineage_of(doc: TreeDoc, node_id: str) -> list[TaskNode]:
        chain: list[TaskNode] = []
        seen: set[str] = set()
        cur: str | None = node_id
        while cur is not None and cur in doc.nodes and cur not in seen:
            seen.add(cur)
            node = doc.nodes[cur]
            chain.append(node)
            cur = node.parent_id
        chain.reverse()
        return chain

    @staticmethod
    def _has_dep_cycle(doc: TreeDoc, src: str, target: str) -> bool:
        stack = [target]
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur == src:
                return True
            if cur in seen or cur not in doc.nodes:
                continue
            seen.add(cur)
            stack.extend(doc.nodes[cur].depends_on)
        return False

    @staticmethod
    def is_ready(doc: TreeDoc, node: TaskNode) -> bool:
        if node.status not in ("pending", "preempted"):
            return False
        for dep in node.depends_on:
            dn = doc.nodes.get(dep)
            if dn is not None and dn.status != "done":
                return False
        return True

    @classmethod
    def rollup_progress(cls, doc: TreeDoc, node_id: str) -> dict[str, Any]:
        kids = cls.children_of(doc, node_id)
        if not kids:
            st = doc.nodes[node_id].status
            done = 1 if st == "done" else 0
            return {"done": done, "total": 1, "pct": 100.0 if done else 0.0}
        done_sum, tot_sum = 0, 0
        for k in kids:
            sub = cls.rollup_progress(doc, k.id)
            done_sum += sub["done"]
            tot_sum += sub["total"]
        pct = round(done_sum / max(tot_sum, 1) * 100.0, 1)
        return {"done": done_sum, "total": tot_sum, "pct": pct}

    def ready_batch(self, *, limit: int = 5, tag: str | None = None) -> list[dict[str, Any]]:
        """Return up to `limit` mutually independent ready leaf tasks.

        Filters out nodes that already hold active (`running`/`waiting`) handles
        and enforces mutual exclusion across `exclusive:<group>` tags so external
        schedulers/executors can dispatch returned tasks safely in parallel.
        """
        doc = self.store.load()
        busy_ids = {
            n.id for n in doc.nodes.values()
            if any(h.status in ("running", "waiting") for h in n.async_handles)
        }
        prio_ord = {p: i for i, p in enumerate(VALID_PRIORITIES)}
        cands = [
            n for n in sorted(doc.nodes.values(), key=lambda x: (prio_ord.get(x.priority, 9), x.id))
            if self.is_ready(doc, n) and not self.children_of(doc, n.id) and n.id not in busy_ids
        ]
        if tag:
            t_low = tag.strip().lower()
            cands = [n for n in cands if any(x.lower() == t_low for x in n.tags)]
        picked: list[dict[str, Any]] = []
        used_excl: set[str] = set()
        for n in cands:
            if len(picked) >= max(1, int(limit)):
                break
            excl = {t for t in n.tags if t.startswith("exclusive:")}
            if excl & used_excl:
                continue
            used_excl.update(excl)
            picked.append({
                "id": n.id,
                "title": n.title,
                "priority": n.priority,
                "parent_id": n.parent_id,
                "tags": list(n.tags),
                "metadata": dict(n.metadata),
            })
        return picked

    @staticmethod
    def _prune_focus_stack(doc: TreeDoc) -> list[str]:
        """Remove missing or terminal nodes from focus_stack and fix dangling active_node_id."""
        removed: list[str] = []
        kept: list[FocusFrame] = []
        seen: set[str] = set()
        for frame in doc.focus_stack:
            node = doc.nodes.get(frame.node_id)
            if node is None or node.status in TERMINAL_STATUSES or frame.node_id in seen:
                removed.append(frame.node_id)
                continue
            seen.add(frame.node_id)
            kept.append(frame)
        doc.focus_stack = kept
        if doc.active_node_id is not None:
            act = doc.nodes.get(doc.active_node_id)
            if act is None or act.status in TERMINAL_STATUSES:
                doc.active_node_id = None
        return removed

    # --- Node mutations & Checklist Gate -----------------------------------

    def add_node(
        self,
        title: str,
        *,
        parent_id: str | None = None,
        node_id: str | None = None,
        priority: str = "P1",
        owner: str = "agent",
        summary: str = "",
        acceptance_criteria: list[str] | None = None,
        checklist: list[str | dict[str, Any]] | None = None,
        depends_on: list[str] | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "pending",
        claim_handle_id: str | None = None,
        claim_kind: str = "experiment",
        claim_label: str = "",
        claim_ref: str = "",
    ) -> TaskNode:
        with self.store.lock():
            doc = self.store.load()
            if priority not in VALID_PRIORITIES:
                raise ValueError(f"Invalid priority {priority!r}; expected {VALID_PRIORITIES}")
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status {status!r}; expected {VALID_STATUSES}")
            if parent_id is not None and parent_id not in doc.nodes:
                raise KeyError(f"Parent node {parent_id!r} not found")
            nid = node_id or f"T-{doc.next_seq}"
            if nid in doc.nodes:
                raise ValueError(f"Node id {nid!r} already exists")
            deps = list(depends_on or [])
            for dep in deps:
                if dep not in doc.nodes:
                    raise KeyError(f"Dependency {dep!r} not found")
            hid = (claim_handle_id or "").strip()
            if hid and status in TERMINAL_STATUSES:
                raise ValueError(f"Cannot claim node created with terminal status {status!r}")
            items: list[CheckItem] = []
            for idx, raw in enumerate(checklist or [], 1):
                if isinstance(raw, dict):
                    items.append(CheckItem.from_dict(raw))
                else:
                    s = str(raw).strip()
                    if not s:
                        continue
                    if "=" in s:
                        k, lbl = s.split("=", 1)
                        items.append(CheckItem(key=k.strip(), label=lbl.strip()))
                    else:
                        items.append(CheckItem(key=f"C-{idx}", label=s))
            effective_status = "in_progress" if hid else status
            handles: list[AsyncHandle] = []
            hkind = claim_kind.strip() or "experiment"
            if hid:
                handles.append(
                    AsyncHandle(
                        handle_id=hid,
                        kind=hkind,
                        label=claim_label.strip() or title.strip(),
                        status="running",
                        ref=claim_ref.strip(),
                    )
                )
            node = TaskNode(
                id=nid,
                title=title.strip(),
                parent_id=parent_id,
                status=effective_status,
                priority=priority,
                owner=owner,
                summary=summary.strip(),
                acceptance_criteria=[c.strip() for c in (acceptance_criteria or []) if c.strip()],
                checklist=items,
                depends_on=deps,
                tags=[t.strip() for t in (tags or []) if t.strip()],
                metadata=dict(metadata or {}),
                async_handles=handles,
            )
            doc.nodes[nid] = node
            doc.next_seq += 1
            if status == "in_progress":
                prev_id = doc.active_node_id
                if prev_id and prev_id != nid and prev_id in doc.nodes:
                    prev = doc.nodes[prev_id]
                    if prev.status == "in_progress":
                        prev.status = "preempted"
                        prev.updated_at = utc_now()
                    if not any(f.node_id == prev_id for f in doc.focus_stack):
                        doc.focus_stack.append(FocusFrame(node_id=prev_id, reason="auto-captured"))
                doc.active_node_id = nid
                doc.focus_stack = [f for f in doc.focus_stack if f.node_id != nid]
                doc.focus_stack.append(FocusFrame(node_id=nid, reason="started", preempted_node_id=prev_id or ""))
            evt: dict[str, Any] = {"type": "add_claim" if hid else "add", "node_id": nid, "parent_id": parent_id, "title": node.title}
            if hid:
                evt.update({"handle_id": hid, "kind": hkind})
            self.store.save(doc, event=evt)
            return node

    def update_check_item(self, node_id: str, item_key: str, *, status: str, note: str = "") -> CheckItem:
        if status not in VALID_CHECK_STATUSES:
            raise ValueError(f"Invalid check status {status!r}; expected {VALID_CHECK_STATUSES}")
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            for item in node.checklist:
                if item.key == item_key or item.label == item_key:
                    item.status = status
                    if note.strip():
                        item.note = note.strip()
                    item.updated_at = utc_now()
                    node.updated_at = utc_now()
                    self.store.save(doc, event={"type": "check_update", "node_id": node_id, "key": item.key, "status": status})
                    return item
            raise KeyError(f"Checklist item {item_key!r} not found on {node_id}")

    def set_extension(self, key: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        """Store or remove a namespaced external extension payload (rendered generically in UI)."""
        k = key.strip()
        if not k:
            raise ValueError("Extension key must be non-empty")
        with self.store.lock():
            doc = self.store.load()
            if payload is None:
                doc.extensions.pop(k, None)
                self.store.save(doc, event={"type": "ext_delete", "key": k})
                return {}
            doc.extensions[k] = payload
            self.store.save(doc, event={"type": "ext_set", "key": k})
            return payload

    def update_node(
        self,
        node_id: str,
        *,
        title: str | None = None,
        priority: str | None = None,
        owner: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        blocked_reason: str | None = None,
        parent_id: str | None = None,
        add_tags: list[str] | None = None,
    ) -> TaskNode:
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            if title is not None:
                node.title = title.strip()
            if priority is not None:
                if priority not in VALID_PRIORITIES:
                    raise ValueError(f"Invalid priority {priority!r}")
                node.priority = priority
            if owner is not None:
                node.owner = owner
            if summary is not None:
                node.summary = summary.strip()
            if status is not None:
                if status not in VALID_STATUSES:
                    raise ValueError(f"Invalid status {status!r}")
                node.status = status
                if status in TERMINAL_STATUSES:
                    self._prune_focus_stack(doc)
            if blocked_reason is not None:
                node.blocked_reason = blocked_reason.strip()
            if parent_id is not None:
                if parent_id == node_id or parent_id not in doc.nodes:
                    raise ValueError(f"Invalid parent_id {parent_id!r}")
                if node_id in [x.id for x in self.lineage_of(doc, parent_id)]:
                    raise ValueError("Reparenting would create a tree cycle")
                node.parent_id = parent_id
            if add_tags:
                for t in add_tags:
                    ts = t.strip()
                    if ts and ts not in node.tags:
                        node.tags.append(ts)
            node.updated_at = utc_now()
            self.store.save(doc, event={"type": "update", "node_id": node_id, "status": node.status, "priority": node.priority})
            return node

    def add_dependency(self, node_id: str, dep_id: str) -> TaskNode:
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            self._require(doc, dep_id)
            if node_id == dep_id or self._has_dep_cycle(doc, node_id, dep_id):
                raise ValueError(f"Dependency {node_id} -> {dep_id} creates a cycle")
            if dep_id not in node.depends_on:
                node.depends_on.append(dep_id)
                node.updated_at = utc_now()
                self.store.save(doc, event={"type": "dep_add", "node_id": node_id, "dep_id": dep_id})
            return node

    # --- Focus / Interrupt Preemption Stack --------------------------------

    def push_focus(
        self,
        node_id: str,
        *,
        reason: str = "",
        checkpoint_summary: str = "",
        checkpoint_next: str = "",
        target_next: str = "",
        artifacts: list[str] | None = None,
    ) -> TaskNode:
        """Preempt active node (saving its checkpoint via checkpoint_summary/checkpoint_next)
        and focus `node_id` (optionally setting `target_next` on `node_id`).
        """
        with self.store.lock():
            doc = self.store.load()
            self._prune_focus_stack(doc)
            target = self._require(doc, node_id)
            if target.status in TERMINAL_STATUSES:
                raise ValueError(f"Cannot push focus onto terminal node {node_id} ({target.status})")
            prev_id = doc.active_node_id or ""
            if prev_id and prev_id != node_id and prev_id in doc.nodes:
                prev = doc.nodes[prev_id]
                if prev.status == "in_progress":
                    prev.status = "preempted"
                if checkpoint_summary or checkpoint_next or artifacts:
                    prev.checkpoint = Checkpoint(
                        summary=checkpoint_summary or (prev.checkpoint.summary if prev.checkpoint else ""),
                        next_action=checkpoint_next or (prev.checkpoint.next_action if prev.checkpoint else ""),
                        artifacts=list(artifacts) if artifacts else (prev.checkpoint.artifacts if prev.checkpoint else []),
                    )
                elif prev.checkpoint is None:
                    prev.checkpoint = Checkpoint(summary=f"Preempted by {node_id}: {reason or target.title}")
                prev.updated_at = utc_now()
                if not doc.focus_stack or doc.focus_stack[-1].node_id != prev_id:
                    doc.focus_stack.append(FocusFrame(node_id=prev_id, reason="auto-captured"))

            if target_next.strip():
                target.checkpoint = Checkpoint(
                    summary=target.checkpoint.summary if target.checkpoint else "",
                    next_action=target_next.strip(),
                    artifacts=list(target.checkpoint.artifacts) if target.checkpoint else [],
                )
            doc.focus_stack = [f for f in doc.focus_stack if f.node_id != node_id]
            doc.focus_stack.append(FocusFrame(node_id=node_id, reason=reason, preempted_node_id=prev_id))
            target.status = "in_progress"
            target.updated_at = utc_now()
            doc.active_node_id = node_id
            self.store.save(doc, event={"type": "focus_push", "node_id": node_id, "preempted": prev_id, "reason": reason})
            return target

    def pop_focus(self, *, note: str = "") -> str | None:
        with self.store.lock():
            doc = self.store.load()
            self._prune_focus_stack(doc)
            popped: str | None = None
            if doc.active_node_id is not None:
                if doc.focus_stack and doc.focus_stack[-1].node_id == doc.active_node_id:
                    popped = doc.focus_stack.pop().node_id
                else:
                    popped = doc.active_node_id
                    doc.focus_stack = [f for f in doc.focus_stack if f.node_id != popped]
                if popped in doc.nodes and doc.nodes[popped].status == "in_progress":
                    doc.nodes[popped].status = "paused"
                    doc.nodes[popped].updated_at = utc_now()
            restored: str | None = None
            while doc.focus_stack:
                cand = doc.focus_stack[-1].node_id
                if cand in doc.nodes and doc.nodes[cand].status not in TERMINAL_STATUSES:
                    doc.nodes[cand].status = "in_progress"
                    doc.nodes[cand].updated_at = utc_now()
                    restored = cand
                    break
                doc.focus_stack.pop()
            doc.active_node_id = restored
            self.store.save(doc, event={"type": "focus_pop", "popped": popped, "restored": restored, "note": note})
            return restored

    def save_checkpoint(
        self, node_id: str, summary: str, next_action: str = "", artifacts: list[str] | None = None
    ) -> TaskNode:
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            node.checkpoint = Checkpoint(summary=summary.strip(), next_action=next_action.strip(), artifacts=list(artifacts or []))
            node.updated_at = utc_now()
            self.store.save(doc, event={"type": "checkpoint", "node_id": node_id, "summary": summary[:120]})
            return node

    def complete_node(
        self,
        node_id: str,
        *,
        evidence: str = "",
        ref: str = "",
        force: bool = False,
        auto_pop: bool = False,
    ) -> TaskNode:
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            if node.checklist and not force:
                unresolved = [c.key for c in node.checklist if c.status == "pending" or not c.note.strip()]
                if unresolved:
                    raise ValueError(
                        f"Node {node_id} has {len(unresolved)} incomplete checklist item(s) without status/note: {unresolved}"
                    )
            if node.acceptance_criteria and not evidence.strip() and not node.evidence and not force:
                raise ValueError(
                    f"Node {node_id} has acceptance criteria ({len(node.acceptance_criteria)}); "
                    "provide --evidence to satisfy the completion gate (or pass force=True)."
                )
            if evidence.strip():
                node.evidence.append(EvidenceItem(note=evidence.strip(), ref=ref.strip()))
            node.status = "done"
            node.blocked_reason = ""
            node.updated_at = utc_now()
            self._prune_focus_stack(doc)
            if auto_pop and doc.active_node_id is None:
                while doc.focus_stack:
                    cand = doc.focus_stack[-1].node_id
                    if cand in doc.nodes and doc.nodes[cand].status not in TERMINAL_STATUSES:
                        doc.nodes[cand].status = "in_progress"
                        doc.nodes[cand].updated_at = utc_now()
                        doc.active_node_id = cand
                        break
                    doc.focus_stack.pop()
            self.store.save(doc, event={"type": "done", "node_id": node_id, "evidence": evidence[:120], "ref": ref})
            return node

    def claim_node(
        self,
        node_id: str,
        handle_id: str,
        kind: str,
        label: str,
        ref: str = "",
    ) -> TaskNode:
        """Atomically mark a node in_progress and attach/refresh a running async handle."""
        hid = handle_id.strip()
        hkind = kind.strip() or "job"
        hlabel = label.strip()
        href = ref.strip()
        if not hid:
            raise ValueError("handle_id must be non-empty")
        if not hlabel:
            raise ValueError("label must be non-empty")
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            if node.status in TERMINAL_STATUSES:
                raise ValueError(f"Cannot claim terminal node {node_id} ({node.status})")
            now = utc_now()
            node.status = "in_progress"
            node.blocked_reason = ""
            node.updated_at = now
            for h in node.async_handles:
                if h.handle_id == hid:
                    h.kind, h.label, h.status, h.ref, h.updated_at = hkind, hlabel, "running", href, now
                    break
            else:
                node.async_handles.append(
                    AsyncHandle(handle_id=hid, kind=hkind, label=hlabel, status="running", ref=href, updated_at=now)
                )
            self.store.save(
                doc,
                event={"type": "claim", "node_id": node_id, "handle_id": hid, "kind": hkind, "status": "running"},
            )
            return node

    def upsert_handle(
        self, node_id: str, handle_id: str, kind: str, label: str, *, status: str = "running", ref: str = ""
    ) -> AsyncHandle:
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            for h in node.async_handles:
                if h.handle_id == handle_id:
                    h.kind, h.label, h.status, h.ref, h.updated_at = kind, label, status, ref, utc_now()
                    node.updated_at = utc_now()
                    self.store.save(doc, event={"type": "handle_update", "node_id": node_id, "handle_id": handle_id, "status": status})
                    return h
            h = AsyncHandle(handle_id=handle_id, kind=kind, label=label, status=status, ref=ref)
            node.async_handles.append(h)
            node.updated_at = utc_now()
            self.store.save(doc, event={"type": "handle_add", "node_id": node_id, "handle_id": handle_id, "status": status})
            return h

    # --- Human Inbox (asynchronous human -> agent steering) ----------------

    def add_human_note(self, node_id: str, text: str, *, author: str = "human", action: str = "comment") -> HumanNote:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Human note text must be non-empty")
        if action not in VALID_INBOX_ACTIONS:
            raise ValueError(f"Invalid inbox action {action!r}; expected {VALID_INBOX_ACTIONS}")
        with self.store.lock():
            doc = self.store.load()
            if node_id and node_id not in doc.nodes:
                raise KeyError(f"Node {node_id!r} not found")
            nid = f"N-{doc.next_note_seq}"
            doc.next_note_seq += 1
            note = HumanNote(note_id=nid, node_id=node_id, author=author, text=cleaned, action=action)
            doc.human_inbox.append(note)
            self.store.save(doc, event={"type": "human_note", "note_id": nid, "node_id": node_id, "action": action})
            return note

    def list_human_notes(self, *, unread_only: bool = False) -> list[HumanNote]:
        doc = self.store.load()
        return [n for n in doc.human_inbox if not unread_only or not n.acked]

    def ack_human_note(self, note_id: str) -> HumanNote:
        with self.store.lock():
            doc = self.store.load()
            for n in doc.human_inbox:
                if n.note_id == note_id:
                    n.acked = True
                    n.acked_at = utc_now()
                    self.store.save(doc, event={"type": "human_note_ack", "note_id": note_id})
                    return n
            raise KeyError(f"Human note {note_id!r} not found")

    # --- Structural Health Audit & Safe Repair (`tt doctor`) ---------------

    def audit_health(self, *, max_handle_age_hours: float = 6.0, orphan_minutes: float = 30.0) -> dict[str, Any]:
        """Mechanically inspect tree consistency, focus stack hygiene, handles & inbox."""
        doc = self.store.load()
        now = dt.datetime.now(dt.timezone.utc)
        issues: list[dict[str, Any]] = []

        def add_issue(severity: str, code: str, node_id: str, message: str, **extra: Any) -> None:
            rec: dict[str, Any] = {"severity": severity, "code": code, "node_id": node_id, "message": message}
            rec.update(extra)
            issues.append(rec)

        if doc.active_node_id:
            act = doc.nodes.get(doc.active_node_id)
            if act is None:
                add_issue("error", "ACTIVE_NODE_MISSING", doc.active_node_id, f"active_node_id {doc.active_node_id} does not exist.")
            elif act.status in TERMINAL_STATUSES:
                add_issue("error", "ACTIVE_NODE_TERMINAL", act.id, f"active_node_id {act.id} has terminal status '{act.status}'.")

        seen_frames: set[str] = set()
        for f in doc.focus_stack:
            if f.node_id in seen_frames:
                add_issue("error", "DUPLICATE_FOCUS_FRAME", f.node_id, f"Node {f.node_id} appears multiple times in focus_stack.")
                continue
            seen_frames.add(f.node_id)
            n = doc.nodes.get(f.node_id)
            if n is None:
                add_issue("error", "MISSING_FOCUS_FRAME", f.node_id, f"focus_stack references missing node {f.node_id}.")
            elif n.status in TERMINAL_STATUSES:
                add_issue("error", "TERMINAL_IN_FOCUS_STACK", n.id, f"Terminal node {n.id} ({n.status}) is still on focus_stack.")
            elif f.node_id != doc.active_node_id and n.status == "in_progress":
                add_issue("warning", "STACK_SUSPENDED_STILL_IN_PROGRESS", n.id, f"Non-active focus_stack frame {n.id} is still marked 'in_progress'.")

        parent_ids = {n.parent_id for n in doc.nodes.values() if n.parent_id}
        for n in sorted(doc.nodes.values(), key=lambda x: x.id):
            if n.parent_id and n.parent_id not in doc.nodes:
                add_issue("error", "DANGLING_PARENT", n.id, f"Node {n.id} references missing parent {n.parent_id}.")
            for dep in n.depends_on:
                if dep not in doc.nodes:
                    add_issue("error", "DANGLING_DEPENDENCY", n.id, f"Node {n.id} depends on missing node {dep}.")
            for h in n.async_handles:
                if h.status not in ("running", "waiting"):
                    continue
                if n.status in TERMINAL_STATUSES:
                    add_issue("warning", "RUNNING_HANDLE_ON_TERMINAL_NODE", n.id, f"Terminal node {n.id} ({n.status}) still holds active handle '{h.handle_id}' ({h.kind}).")
                elif h.kind != "cron" and max_handle_age_hours > 0:
                    try:
                        ht = dt.datetime.fromisoformat(h.updated_at.replace("Z", "+00:00"))
                        age_h = (now - ht).total_seconds() / 3600.0
                        if age_h > max_handle_age_hours:
                            add_issue("warning", "STALE_RUNNING_HANDLE", n.id, f"Handle '{h.handle_id}' on {n.id} has not updated for {age_h:.1f}h (>{max_handle_age_hours:.1f}h).")
                    except ValueError:
                        pass
            if n.status == "in_progress" and n.id not in parent_ids:
                if not any(h.status == "running" for h in n.async_handles):
                    age_min: float | None = None
                    try:
                        ut = dt.datetime.fromisoformat(n.updated_at.replace("Z", "+00:00"))
                        age_min = max(0.0, (now - ut).total_seconds() / 60.0)
                    except ValueError:
                        age_min = None
                    if age_min is not None and orphan_minutes >= 0 and age_min >= orphan_minutes:
                        add_issue(
                            "warning",
                            "ORPHAN_ACTIVE_TASK",
                            n.id,
                            f"[STALE {age_min:.0f}m] Leaf node {n.id} is in_progress without any running handle; run `tt claim` or pause/done.",
                            stale_minutes=round(age_min, 1),
                        )
                    else:
                        age_s = f" ({age_min:.0f}m)" if age_min is not None else ""
                        add_issue(
                            "warning",
                            "ORPHAN_ACTIVE_TASK",
                            n.id,
                            f"Leaf node {n.id} is in_progress without any running handle{age_s}; run `tt claim` or pause/done.",
                        )

        for note in doc.human_inbox:
            if not note.text.strip():
                add_issue("warning", "EMPTY_HUMAN_NOTE", note.node_id or "ROOT", f"Human Inbox note {note.note_id} has empty text.")

        err_cnt = sum(1 for x in issues if x["severity"] == "error")
        warn_cnt = sum(1 for x in issues if x["severity"] != "error")
        return {"ok": err_cnt == 0, "error_count": err_cnt, "warning_count": warn_cnt, "issues": issues}

    def repair_health(self, *, drop_empty_acked_notes: bool = True) -> dict[str, Any]:
        """Auto-repair safe structural invariants (prunes terminal stack frames & blank acked notes)."""
        with self.store.lock():
            doc = self.store.load()
            pruned_frames = self._prune_focus_stack(doc)
            dropped_notes: list[str] = []
            if drop_empty_acked_notes:
                kept_notes: list[HumanNote] = []
                for note in doc.human_inbox:
                    if note.acked and not note.text.strip():
                        dropped_notes.append(note.note_id)
                    else:
                        kept_notes.append(note)
                doc.human_inbox = kept_notes
            if pruned_frames or dropped_notes:
                self.store.save(doc, event={"type": "doctor_repair", "pruned_frames": pruned_frames, "dropped_notes": dropped_notes})
            return {"pruned_frames": pruned_frames, "dropped_notes": dropped_notes}

    # --- Compaction-Proof Resume Packet & Views ----------------------------

    def build_resume_packet(self) -> dict[str, Any]:
        doc = self.store.load()
        active_id = doc.active_node_id
        active_node = doc.nodes.get(active_id) if active_id else None
        lineage = self.lineage_of(doc, active_id) if active_node else []
        suspended: list[dict[str, Any]] = []
        for frame in reversed(doc.focus_stack):
            if frame.node_id == active_id:
                continue
            n = doc.nodes.get(frame.node_id)
            if not n or n.status in TERMINAL_STATUSES:
                continue
            suspended.append({
                "id": n.id,
                "title": n.title,
                "status": n.status,
                "priority": n.priority,
                "checkpoint": n.checkpoint.summary if n.checkpoint else "",
                "next_action": n.checkpoint.next_action if n.checkpoint else "",
                "reason": frame.reason,
            })
        handles = [
            {"node_id": n.id, "node_title": n.title, "handle_id": h.handle_id, "kind": h.kind, "label": h.label, "status": h.status, "ref": h.ref}
            for n in doc.nodes.values()
            for h in n.async_handles
            if h.status in ("running", "waiting")
        ]
        unread = [
            {"note_id": x.note_id, "node_id": x.node_id, "author": x.author, "action": x.action, "text": x.text, "created_at": x.created_at}
            for x in doc.human_inbox if not x.acked
        ]
        ready = self.ready_batch(limit=8)
        counts = {s: sum(1 for n in doc.nodes.values() if n.status == s) for s in VALID_STATUSES}
        return {
            "project": doc.project,
            "updated_at": doc.updated_at,
            "counts": counts,
            "active": active_node.to_dict() if active_node else None,
            "active_lineage": [{"id": x.id, "title": x.title, "status": x.status} for x in lineage],
            "suspended_stack": suspended,
            "running_handles": handles,
            "unread_human_notes": unread,
            "ready_queue": ready,
            "extensions": dict(doc.extensions),
        }

    def render_resume_markdown(self) -> str:
        """Compact (<600 tokens) prompt-ready recovery summary after context compaction."""
        p = self.build_resume_packet()
        lines = [f"# Task-Tree Resume: {p['project']} (updated {p['updated_at']})"]
        c = p["counts"]
        lines.append(
            f"Summary: {c['done']} done | {c['in_progress']} active | {c['preempted']} preempted | "
            f"{c['blocked']} blocked | {c['pending']} pending | {c['paused']} paused"
        )
        if p["unread_human_notes"]:
            lines.append("\n## Unread Human Inbox (Read First!)")
            for n in p["unread_human_notes"]:
                lines.append(f"- [{n['note_id']}] ({n['action']}) on `{n['node_id'] or 'ROOT'}`: {n['text']}")
        if p["active"]:
            chain = " -> ".join(f"{x['id']} {x['title']}" for x in p["active_lineage"])
            lines.append(f"\n## Active Focus\n- Lineage: {chain}")
            cp = p["active"].get("checkpoint") or {}
            if cp.get("next_action"):
                lines.append(f"- Next Action: {cp['next_action']}")
        if p["suspended_stack"]:
            lines.append("\n## Preempted / Suspended Focus Stack (Pop to Resume)")
            for i, s in enumerate(p["suspended_stack"], 1):
                lines.append(f"- #{i} [{s['priority']}] `{s['id']}` {s['title']} ({s['status']})")
                if s["checkpoint"]:
                    lines.append(f"  - Checkpoint: {s['checkpoint']}")
                if s["next_action"]:
                    lines.append(f"  - Resume Next: {s['next_action']}")
        if p["running_handles"]:
            lines.append("\n## Running Async Handles")
            for h in p["running_handles"]:
                lines.append(f"- `{h['handle_id']}` [{h['kind']}:{h['status']}] on `{h['node_id']}` — {h['label']} ({h['ref']})")
        if p["ready_queue"]:
            lines.append("\n## Ready Independent Leaf Tasks")
            for r in p["ready_queue"][:5]:
                lines.append(f"- [{r['priority']}] `{r['id']}` {r['title']}")
        return "\n".join(lines)

    def render_ascii_tree(self) -> str:
        doc = self.store.load()
        icons = {"done": "✓", "in_progress": "▶", "preempted": "⏸", "blocked": "✖", "paused": "◌", "pending": "○", "cancelled": "–"}
        lines = [f"{doc.project}  (active: {doc.active_node_id or 'none'}, stack: {[f.node_id for f in doc.focus_stack]})"]

        def walk(pid: str | None, prefix: str) -> None:
            kids = self.children_of(doc, pid)
            for idx, n in enumerate(kids):
                last = idx == len(kids) - 1
                branch = "└── " if last else "├── "
                prog = self.rollup_progress(doc, n.id)
                pct_s = f" [{prog['done']}/{prog['total']}]" if self.children_of(doc, n.id) else ""
                star = " ★ACTIVE" if n.id == doc.active_node_id else ""
                lines.append(f"{prefix}{branch}{icons.get(n.status, '?')} [{n.priority}] {n.id} {n.title} ({n.status}){pct_s}{star}")
                walk(n.id, prefix + ("    " if last else "│   "))

        walk(None, "")
        return "\n".join(lines)

    @staticmethod
    def _require(doc: TreeDoc, node_id: str) -> TaskNode:
        if node_id not in doc.nodes:
            raise KeyError(f"Node {node_id!r} not found")
        return doc.nodes[node_id]
