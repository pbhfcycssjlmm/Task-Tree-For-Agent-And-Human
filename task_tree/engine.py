# SPDX-License-Identifier: Apache-2.0
"""Task-Tree engine: hierarchy ops, Focus/Interrupt preemption stack, gates & resume."""
from __future__ import annotations

import datetime as dt
from typing import Any

from .models import (
    AsyncHandle,
    AuditPolicy,
    AuditRecord,
    Checkpoint,
    EvidenceItem,
    FocusFrame,
    HumanNote,
    ResourceSlot,
    TERMINAL_STATUSES,
    TaskNode,
    VALID_AUDIT_ITEM_STATUSES,
    VALID_PRIORITIES,
    VALID_RESOURCE_STATUSES,
    VALID_STATUSES,
    utc_now,
)
from .store import TreeDoc, TreeStore


def _parse_utc(ts: str) -> dt.datetime | None:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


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

    # --- Node mutations ----------------------------------------------------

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
        depends_on: list[str] | None = None,
        tags: list[str] | None = None,
        status: str = "pending",
    ) -> TaskNode:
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
        node = TaskNode(
            id=nid,
            title=title.strip(),
            parent_id=parent_id,
            status=status,
            priority=priority,
            owner=owner,
            summary=summary.strip(),
            acceptance_criteria=[c.strip() for c in (acceptance_criteria or []) if c.strip()],
            depends_on=deps,
            tags=[t.strip() for t in (tags or []) if t.strip()],
        )
        doc.nodes[nid] = node
        doc.next_seq += 1
        if status == "in_progress":
            doc.active_node_id = nid
            if not any(f.node_id == nid for f in doc.focus_stack):
                doc.focus_stack.append(FocusFrame(node_id=nid, reason="started"))
        self.store.save(doc, event={"type": "add", "node_id": nid, "parent_id": parent_id, "title": node.title})
        return node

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
    ) -> TaskNode:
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
        if blocked_reason is not None:
            node.blocked_reason = blocked_reason.strip()
        if parent_id is not None:
            if parent_id == node_id or parent_id not in doc.nodes:
                raise ValueError(f"Invalid parent_id {parent_id!r}")
            if node_id in [x.id for x in self.lineage_of(doc, parent_id)]:
                raise ValueError("Reparenting would create a tree cycle")
            node.parent_id = parent_id
        node.updated_at = utc_now()
        self.store.save(doc, event={"type": "update", "node_id": node_id, "status": node.status, "priority": node.priority})
        return node

    def add_dependency(self, node_id: str, dep_id: str) -> TaskNode:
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
        artifacts: list[str] | None = None,
    ) -> TaskNode:
        """Switch active focus to `node_id`, automatically preempting & checkpointing the previous focus."""
        doc = self.store.load()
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

        # Deduplicate target if already on stack, then push to top
        doc.focus_stack = [f for f in doc.focus_stack if f.node_id != node_id]
        doc.focus_stack.append(FocusFrame(node_id=node_id, reason=reason, preempted_node_id=prev_id))
        target.status = "in_progress"
        target.updated_at = utc_now()
        doc.active_node_id = node_id
        self.store.save(doc, event={"type": "focus_push", "node_id": node_id, "preempted": prev_id, "reason": reason})
        return target

    def pop_focus(self, *, note: str = "") -> str | None:
        """Pop the top focus frame and restore the most recent non-terminal suspended node."""
        doc = self.store.load()
        popped = doc.focus_stack.pop().node_id if doc.focus_stack else doc.active_node_id
        if popped and popped in doc.nodes and doc.nodes[popped].status == "in_progress":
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
        doc = self.store.load()
        node = self._require(doc, node_id)
        node.checkpoint = Checkpoint(summary=summary.strip(), next_action=next_action.strip(), artifacts=list(artifacts or []))
        node.updated_at = utc_now()
        self.store.save(doc, event={"type": "checkpoint", "node_id": node_id, "summary": summary[:120]})
        return node

    def complete_node(self, node_id: str, *, evidence: str = "", ref: str = "", force: bool = False) -> TaskNode:
        doc = self.store.load()
        node = self._require(doc, node_id)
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
        self.store.save(doc, event={"type": "done", "node_id": node_id, "evidence": evidence[:120], "ref": ref})
        return node

    def upsert_handle(
        self,
        node_id: str,
        handle_id: str,
        kind: str,
        label: str,
        *,
        status: str = "running",
        ref: str = "",
        resource: str = "",
    ) -> AsyncHandle:
        doc = self.store.load()
        node = self._require(doc, node_id)
        res_id = resource.strip()
        if res_id and status in ("running", "waiting"):
            slot = doc.resources.get(res_id)
            if slot and slot.status in ("excluded", "maintenance"):
                raise ValueError(
                    f"Resource {res_id!r} is {slot.status} ({slot.note or 'no reason'}); "
                    "cannot lease it to an active handle."
                )
            for other_n in doc.nodes.values():
                for oh in other_n.async_handles:
                    if oh.handle_id != handle_id and oh.resource == res_id and oh.status in ("running", "waiting"):
                        raise ValueError(
                            f"Resource conflict: {res_id!r} is already leased by handle "
                            f"{oh.handle_id!r} on {other_n.id} ({oh.label})."
                        )
        for h in node.async_handles:
            if h.handle_id == handle_id:
                h.kind, h.label, h.status, h.ref, h.updated_at = kind, label, status, ref, utc_now()
                if resource or status in ("done", "failed"):
                    h.resource = res_id if resource else h.resource
                node.updated_at = utc_now()
                self.store.save(doc, event={"type": "handle_update", "node_id": node_id, "handle_id": handle_id, "status": status, "resource": h.resource})
                return h
        h = AsyncHandle(handle_id=handle_id, kind=kind, label=label, status=status, ref=ref, resource=res_id)
        node.async_handles.append(h)
        node.updated_at = utc_now()
        self.store.save(doc, event={"type": "handle_add", "node_id": node_id, "handle_id": handle_id, "status": status, "resource": res_id})
        return h

    # --- Resource Pool & Parallel Dispatch Planning ------------------------

    def set_resource(
        self, resource_id: str, *, group: str = "default", status: str = "idle", note: str = ""
    ) -> ResourceSlot:
        if status not in VALID_RESOURCE_STATUSES:
            raise ValueError(f"Invalid resource status {status!r}; expected {VALID_RESOURCE_STATUSES}")
        doc = self.store.load()
        rid = resource_id.strip()
        if not rid:
            raise ValueError("resource_id must be non-empty")
        existing = doc.resources.get(rid)
        slot = ResourceSlot(
            resource_id=rid,
            group=(group or (existing.group if existing else "default")).strip(),
            status=status,
            note=note.strip() if note else (existing.note if existing and status == existing.status else note.strip()),
        )
        doc.resources[rid] = slot
        self.store.save(doc, event={"type": "resource_set", "resource_id": rid, "group": slot.group, "status": status})
        return slot

    def resource_snapshot(self, doc: TreeDoc | None = None) -> list[dict[str, Any]]:
        d = doc or self.store.load()
        leases: dict[str, dict[str, str]] = {}
        for n in d.nodes.values():
            for h in n.async_handles:
                if h.resource and h.status in ("running", "waiting"):
                    leases[h.resource] = {"node_id": n.id, "handle_id": h.handle_id, "label": h.label, "status": h.status}
        out: list[dict[str, Any]] = []
        for rid in sorted(d.resources):
            slot = d.resources[rid]
            lease = leases.get(rid)
            eff = "busy" if (slot.status == "idle" and lease) else slot.status
            out.append({
                "resource_id": slot.resource_id,
                "group": slot.group,
                "status": slot.status,
                "effective_status": eff,
                "note": slot.note,
                "leased_by": lease,
                "updated_at": slot.updated_at,
            })
        return out

    def plan_parallel_dispatch(
        self, *, group: str | None = None, resources: list[str] | None = None
    ) -> dict[str, Any]:
        """Match idle resources in a pool to independent ready leaf tasks (0 conflicts)."""
        doc = self.store.load()
        snap = self.resource_snapshot(doc)
        if resources is not None:
            wanted = {r.strip() for r in resources if r.strip()}
            snap_by_id = {x["resource_id"]: x for x in snap}
            idle_slots: list[dict[str, Any]] = []
            for rid in sorted(wanted):
                s = snap_by_id.get(rid)
                if s is None:
                    idle_slots.append({"resource_id": rid, "group": group or "default", "effective_status": "idle"})
                elif s["effective_status"] == "idle":
                    idle_slots.append(s)
        else:
            idle_slots = [
                s for s in snap
                if s["effective_status"] == "idle" and (not group or s["group"] == group)
            ]

        busy_node_ids = {
            n.id for n in doc.nodes.values()
            if any(h.status in ("running", "waiting") for h in n.async_handles)
        }
        prio_ord = {p: i for i, p in enumerate(VALID_PRIORITIES)}
        ready_leaves = [
            n for n in sorted(doc.nodes.values(), key=lambda x: (prio_ord.get(x.priority, 9), x.id))
            if self.is_ready(doc, n) and not self.children_of(doc, n.id) and n.id not in busy_node_ids
        ]
        if group:
            g_low = group.lower()
            group_matched = [
                n for n in ready_leaves
                if any(t.lower() in (g_low, f"pool:{g_low}", f"group:{g_low}") for t in n.tags)
                or g_low in n.title.lower()
            ]
            if group_matched:
                ready_leaves = group_matched

        assignments: list[dict[str, Any]] = []
        used_excl: set[str] = set()
        slot_idx = 0
        for n in ready_leaves:
            if slot_idx >= len(idle_slots):
                break
            excl_tags = {t for t in n.tags if t.startswith("exclusive:")}
            if excl_tags & used_excl:
                continue
            slot = idle_slots[slot_idx]
            slot_idx += 1
            used_excl.update(excl_tags)
            assignments.append({
                "resource_id": slot["resource_id"],
                "group": slot.get("group", "default"),
                "node_id": n.id,
                "priority": n.priority,
                "title": n.title,
            })
        return {
            "group": group or "all",
            "idle_resources": [s["resource_id"] for s in idle_slots],
            "ready_leaf_count": len(ready_leaves),
            "assignments": assignments,
        }

    # --- Mechanical Self-Audit Cadence & Per-Dimension Gate ----------------

    def configure_audit(
        self,
        *,
        name: str = "Periodic Self-Audit",
        every_n_done: int = 5,
        every_hours: float = 12.0,
        dimensions: list[str] | None = None,
        required_command: str = "",
        enabled: bool = True,
    ) -> AuditPolicy:
        doc = self.store.load()
        dims = [d.strip() for d in (dimensions or []) if d.strip()]
        if enabled and not dims:
            raise ValueError("Enabled audit policy must specify at least one checklist dimension.")
        policy = AuditPolicy(
            name=name.strip() or "Periodic Self-Audit",
            enabled=enabled,
            every_n_done=max(1, int(every_n_done)),
            every_hours=max(0.5, float(every_hours)),
            dimensions=dims,
            required_command=required_command.strip(),
        )
        doc.audit_policy = policy
        self.store.save(doc, event={"type": "audit_configure", "every_n_done": policy.every_n_done, "every_hours": policy.every_hours, "dims": len(dims)})
        return policy

    def audit_status(self, doc: TreeDoc | None = None, *, now_utc: dt.datetime | None = None) -> dict[str, Any]:
        d = doc or self.store.load()
        pol = d.audit_policy
        if not pol or not pol.enabled:
            return {"enabled": False, "overdue": False, "reasons": [], "history_count": len(d.audit_history)}
        done_now = sum(1 for n in d.nodes.values() if n.status == "done" and "self-audit" not in n.tags)
        last = d.audit_history[-1] if d.audit_history else None
        tasks_since = done_now - (last.done_count_at_audit if last else 0)
        now_dt = now_utc or dt.datetime.now(dt.timezone.utc)
        last_dt = _parse_utc(last.completed_at) if last else None
        hours_since = round((now_dt - last_dt).total_seconds() / 3600.0, 2) if last_dt else None
        reasons: list[str] = []
        if tasks_since >= pol.every_n_done:
            reasons.append(f"{tasks_since}/{pol.every_n_done} tasks completed since last audit")
        if hours_since is not None and hours_since >= pol.every_hours:
            reasons.append(f"{hours_since:.1f}h >= {pol.every_hours:.1f}h cadence")
        open_audit = next(
            (n.id for n in d.nodes.values() if "self-audit" in n.tags and n.status not in TERMINAL_STATUSES),
            None,
        )
        return {
            "enabled": True,
            "name": pol.name,
            "every_n_done": pol.every_n_done,
            "every_hours": pol.every_hours,
            "dimensions": list(pol.dimensions),
            "required_command": pol.required_command,
            "tasks_since_last": max(0, tasks_since),
            "hours_since_last": hours_since,
            "overdue": bool(reasons),
            "reasons": reasons,
            "open_audit_node_id": open_audit,
            "last_audit": {
                "audit_id": last.audit_id,
                "completed_at": last.completed_at,
                "verdict": last.verdict,
                "report_path": last.report_path,
                "summary": last.summary,
                "checked_dims": len(last.checks),
            } if last else None,
            "history_count": len(d.audit_history),
        }

    def spawn_audit(self, *, parent_id: str | None = None, reason: str = "") -> TaskNode:
        """Create & focus-push a P0 self-audit node pre-populated with all policy dimensions."""
        doc = self.store.load()
        pol = doc.audit_policy
        if not pol or not pol.dimensions:
            raise ValueError("No audit_policy configured. Run `tt audit configure` first.")
        st = self.audit_status(doc)
        if st.get("open_audit_node_id"):
            oid = str(st["open_audit_node_id"])
            return self.push_focus(oid, reason=reason or "Resume open self-audit")
        title = f"[SELF-AUDIT #{doc.next_audit_seq}] {pol.name}"
        why = reason or (", ".join(st["reasons"]) if st["reasons"] else "Manual / scheduled self-audit")
        summary = f"Triggered: {why}" + (f" | Required command: `{pol.required_command}`" if pol.required_command else "")
        node = self.add_node(
            title,
            parent_id=parent_id,
            priority="P0",
            owner="agent",
            summary=summary,
            acceptance_criteria=list(pol.dimensions),
            tags=["self-audit"],
        )
        return self.push_focus(
            node.id,
            reason=f"Self-audit gate: {why}",
            checkpoint_summary=f"Preempted for {title}",
            checkpoint_next="Resume immediately after `tt audit complete` + `tt pop`",
        )

    def complete_audit(
        self,
        node_id: str,
        *,
        checks: dict[str, dict[str, str]],
        report_path: str = "",
        summary: str = "",
        verdict: str = "PASS",
    ) -> AuditRecord:
        """Hard-validate every audit dimension before recording audit completion & closing the node."""
        doc = self.store.load()
        node = self._require(doc, node_id)
        pol = doc.audit_policy
        required_dims = list(pol.dimensions) if (pol and pol.dimensions) else list(node.acceptance_criteria)
        if not required_dims:
            raise ValueError("No required audit dimensions found on policy or node.")
        missing = [dim for dim in required_dims if dim not in checks]
        if missing:
            raise ValueError(f"Self-audit incomplete! Missing {len(missing)} dimension(s): {missing}")
        norm_checks: dict[str, dict[str, str]] = {}
        for dim in required_dims:
            entry = checks[dim] or {}
            st = str(entry.get("status", "")).strip().lower()
            finding = str(entry.get("finding", "")).strip()
            if st not in VALID_AUDIT_ITEM_STATUSES:
                raise ValueError(f"Invalid status {st!r} for dimension {dim!r}; expected {VALID_AUDIT_ITEM_STATUSES}")
            if not finding:
                raise ValueError(f"Dimension {dim!r} must include a non-empty finding/evidence.")
            norm_checks[dim] = {"status": st, "finding": finding}
        done_now = sum(1 for n in doc.nodes.values() if n.status == "done" and "self-audit" not in n.tags)
        aid = f"A-{doc.next_audit_seq}"
        doc.next_audit_seq += 1
        rec = AuditRecord(
            audit_id=aid,
            node_id=node_id,
            done_count_at_audit=done_now,
            verdict=verdict.strip().upper() or "PASS",
            report_path=report_path.strip(),
            summary=summary.strip() or f"{len(norm_checks)}/{len(required_dims)} dimensions verified",
            checks=norm_checks,
        )
        doc.audit_history.append(rec)
        node.evidence.append(EvidenceItem(note=f"[{aid} {rec.verdict}] {rec.summary}", ref=rec.report_path))
        node.status = "done"
        node.blocked_reason = ""
        node.updated_at = utc_now()
        self.store.save(doc, event={"type": "audit_complete", "audit_id": aid, "node_id": node_id, "verdict": rec.verdict, "dims": len(norm_checks)})
        return rec

    # --- Human Inbox (asynchronous human -> agent steering) ----------------

    def add_human_note(self, node_id: str, text: str, *, author: str = "human", action: str = "comment") -> HumanNote:
        doc = self.store.load()
        if node_id and node_id not in doc.nodes:
            raise KeyError(f"Node {node_id!r} not found")
        nid = f"N-{doc.next_note_seq}"
        doc.next_note_seq += 1
        note = HumanNote(note_id=nid, node_id=node_id, author=author, text=text.strip(), action=action)
        doc.human_inbox.append(note)
        self.store.save(doc, event={"type": "human_note", "note_id": nid, "node_id": node_id, "action": action})
        return note

    def ack_human_note(self, note_id: str) -> HumanNote:
        doc = self.store.load()
        for n in doc.human_inbox:
            if n.note_id == note_id:
                n.acked = True
                n.acked_at = utc_now()
                self.store.save(doc, event={"type": "human_note_ack", "note_id": note_id})
                return n
        raise KeyError(f"Human note {note_id!r} not found")

    # --- Compaction-Proof Resume Packet & Views ----------------------------

    def build_resume_packet(self) -> dict[str, Any]:
        """Return bounded, structured state needed to survive context compaction cleanly."""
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
        handles: list[dict[str, Any]] = []
        for n in doc.nodes.values():
            for h in n.async_handles:
                if h.status in ("running", "waiting"):
                    handles.append({
                        "node_id": n.id,
                        "node_title": n.title,
                        "handle_id": h.handle_id,
                        "kind": h.kind,
                        "label": h.label,
                        "status": h.status,
                        "ref": h.ref,
                        "resource": h.resource,
                    })
        unread = [
            {"note_id": x.note_id, "node_id": x.node_id, "author": x.author, "action": x.action, "text": x.text, "created_at": x.created_at}
            for x in doc.human_inbox if not x.acked
        ]
        ready = [
            {"id": n.id, "title": n.title, "priority": n.priority, "parent_id": n.parent_id}
            for n in sorted(doc.nodes.values(), key=lambda x: (VALID_PRIORITIES.index(x.priority), x.id))
            if self.is_ready(doc, n) and not self.children_of(doc, n.id)
        ][:8]
        counts = {s: sum(1 for n in doc.nodes.values() if n.status == s) for s in VALID_STATUSES}
        resources = self.resource_snapshot(doc)
        parallel_plan = self.plan_parallel_dispatch()
        audit = self.audit_status(doc)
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
            "resources": resources,
            "parallel_dispatch": parallel_plan,
            "audit": audit,
        }

    def render_resume_markdown(self) -> str:
        """Compact (<650 tokens) prompt-ready recovery summary after context compaction."""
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
        audit = p.get("audit") or {}
        if audit.get("enabled"):
            if audit.get("overdue"):
                why = "; ".join(audit.get("reasons") or [])
                lines.append(f"\n## ⚠️ SELF-AUDIT OVERDUE ({audit.get('name')})")
                lines.append(f"- Reason: {why}. Run `tt audit spawn` to push a P0 checklist node before starting new work!")
            else:
                last = audit.get("last_audit") or {}
                lines.append(
                    f"- Self-Audit Cadence: {audit.get('tasks_since_last', 0)}/{audit.get('every_n_done')} tasks"
                    + (f" | last={last.get('audit_id')} {last.get('verdict')} ({last.get('completed_at')})" if last else " | none recorded yet")
                )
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
                res_s = f" @{h['resource']}" if h.get("resource") else ""
                lines.append(f"- `{h['handle_id']}` [{h['kind']}:{h['status']}{res_s}] on `{h['node_id']}` — {h['label']} ({h['ref']})")
        excl = [r for r in p.get("resources") or [] if r["effective_status"] == "excluded"]
        if excl:
            lines.append("\n## Excluded Resources (NEVER TOUCH)")
            for r in excl:
                lines.append(f"- `{r['resource_id']}` [{r['group']}]: {r['note'] or 'excluded'}")
        assigns = (p.get("parallel_dispatch") or {}).get("assignments") or []
        if len(assigns) >= 2:
            lines.append(f"\n## Parallel Dispatch Ready ({len(assigns)} idle slots)")
            for a in assigns:
                lines.append(f"- `{a['resource_id']}` [{a['group']}] <- [{a['priority']}] `{a['node_id']}` {a['title']}")
        if p["ready_queue"]:
            lines.append("\n## Top Ready Leaf Tasks")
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
