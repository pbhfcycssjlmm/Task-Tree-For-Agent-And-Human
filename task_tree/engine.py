# SPDX-License-Identifier: Apache-2.0
"""Task-Tree engine: hierarchy ops, Focus/Interrupt preemption stack, checklist gates & resume."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .models import (
    AsyncHandle,
    CheckItem,
    Checkpoint,
    EvidenceItem,
    FocusFrame,
    HumanNote,
    RESOLVED_CHECK_STATUSES,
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
    def _opt_positive_int(name: str, val: int | None) -> int | None:
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError(f"{name} must be a positive integer, got {val!r}")
        return val

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if isinstance(pid, bool) or pid <= 0:
            return False
        if sys.platform == "win32":
            # Never call os.kill(pid, 0) on Windows: signal 0 is CTRL_C_EVENT
            # and can interrupt console processes or falsely fail with OSError.
            import ctypes

            process_query_limited_info = 0x1000
            still_active = 259
            error_access_denied = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == error_access_denied
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    @staticmethod
    def _probe_heartbeat_file(
        hb_path_str: str, now: dt.datetime, lease_min: float, handle_updated_at: str
    ) -> tuple[bool, str, float | None, str | None]:
        """Return (is_alive, reason, stale_minutes, heartbeat_status)."""
        hb_path = Path(hb_path_str).expanduser()
        if hb_path.is_file():
            try:
                st_mtime = dt.datetime.fromtimestamp(hb_path.stat().st_mtime, tz=dt.timezone.utc)
                age_min = max(0.0, (now - st_mtime).total_seconds() / 60.0)
            except OSError:
                age_min = None
            try:
                raw = hb_path.read_text(encoding="utf-8", errors="ignore").strip()
                if raw.startswith("{"):
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        hb_st = str(data.get("status") or "").strip().lower()
                        if hb_st in {"done", "failed", "cancelled"}:
                            return (
                                False,
                                f"heartbeat file reports terminal status '{hb_st}'",
                                round(age_min, 1) if age_min is not None else 0.0,
                                hb_st,
                            )
            except (OSError, ValueError):
                pass
            if age_min is not None and lease_min > 0 and age_min > lease_min:
                return (
                    False,
                    f"heartbeat file mtime stale for {age_min:.1f}m (>{lease_min:.0f}m)",
                    round(age_min, 1),
                    None,
                )
            return (True, "", None, None)
        # Missing heartbeat file: tolerate brief startup window until lease expires
        try:
            ht = dt.datetime.fromisoformat(handle_updated_at.replace("Z", "+00:00"))
            age_min = max(0.0, (now - ht).total_seconds() / 60.0)
            if lease_min > 0 and age_min > lease_min:
                return (
                    False,
                    f"heartbeat file missing and lease expired ({age_min:.1f}m > {lease_min:.0f}m)",
                    round(age_min, 1),
                    None,
                )
        except ValueError:
            pass
        return (True, "", None, None)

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
        claim_pid: int | None = None,
        claim_lease_minutes: int | None = None,
        claim_heartbeat_file: str | None = None,
    ) -> TaskNode:
        pid_val = self._opt_positive_int("claim_pid", claim_pid)
        lease_val = self._opt_positive_int("claim_lease_minutes", claim_lease_minutes)
        hb_val = claim_heartbeat_file.strip() if claim_heartbeat_file and claim_heartbeat_file.strip() else None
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
                        pid=pid_val,
                        lease_minutes=lease_val,
                        heartbeat_file=hb_val,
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
        metadata: dict[str, Any] | None = None,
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
            if metadata:
                for mk, mv in metadata.items():
                    mks = str(mk).strip()
                    if mks:
                        node.metadata[mks] = mv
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
                unresolved = [
                    c.key
                    for c in node.checklist
                    if c.status not in RESOLVED_CHECK_STATUSES or not c.note.strip()
                ]
                if unresolved:
                    raise ValueError(
                        f"Node {node_id} has {len(unresolved)} unresolved checklist item(s) "
                        f"(require pass/fixed/deferred with note): {unresolved}"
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
        *,
        pid: int | None = None,
        lease_minutes: int | None = None,
        heartbeat_file: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskNode:
        """Atomically mark a node in_progress and attach/refresh a running async handle."""
        hid = handle_id.strip()
        hkind = kind.strip() or "job"
        hlabel = label.strip()
        href = ref.strip()
        pid_val = self._opt_positive_int("pid", pid)
        lease_val = self._opt_positive_int("lease_minutes", lease_minutes)
        hb_val = heartbeat_file.strip() if heartbeat_file and heartbeat_file.strip() else None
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
            is_suspended_frame = (
                node.status == "preempted"
                and node_id != doc.active_node_id
                and any(f.node_id == node_id for f in doc.focus_stack)
            )
            if not is_suspended_frame:
                node.status = "in_progress"
            if metadata:
                for mk, mv in metadata.items():
                    mks = str(mk).strip()
                    if mks:
                        node.metadata[mks] = mv
            node.blocked_reason = ""
            node.updated_at = now
            for h in node.async_handles:
                if h.handle_id == hid:
                    h.kind, h.label, h.status, h.ref, h.updated_at = hkind, hlabel, "running", href, now
                    h.pid, h.lease_minutes, h.heartbeat_file = pid_val, lease_val, hb_val
                    break
            else:
                node.async_handles.append(
                    AsyncHandle(
                        handle_id=hid,
                        kind=hkind,
                        label=hlabel,
                        status="running",
                        ref=href,
                        updated_at=now,
                        pid=pid_val,
                        lease_minutes=lease_val,
                        heartbeat_file=hb_val,
                    )
                )
            evt: dict[str, Any] = {"type": "claim", "node_id": node_id, "handle_id": hid, "kind": hkind, "status": "running"}
            if pid_val is not None:
                evt["pid"] = pid_val
            self.store.save(doc, event=evt)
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
        pid: int | None = None,
        lease_minutes: int | None = None,
        heartbeat_file: str | None = None,
    ) -> AsyncHandle:
        pid_val = self._opt_positive_int("pid", pid)
        lease_val = self._opt_positive_int("lease_minutes", lease_minutes)
        hb_set = heartbeat_file is not None
        hb_val = heartbeat_file.strip() or None if heartbeat_file is not None else None
        with self.store.lock():
            doc = self.store.load()
            node = self._require(doc, node_id)
            now = utc_now()
            for h in node.async_handles:
                if h.handle_id == handle_id:
                    h.kind, h.label, h.status, h.ref, h.updated_at = kind, label, status, ref, now
                    if pid_val is not None:
                        h.pid = pid_val
                    if lease_val is not None:
                        h.lease_minutes = lease_val
                    if hb_set:
                        h.heartbeat_file = hb_val
                    node.updated_at = now
                    self.store.save(doc, event={"type": "handle_update", "node_id": node_id, "handle_id": handle_id, "status": status})
                    return h
            h = AsyncHandle(
                handle_id=handle_id,
                kind=kind,
                label=label,
                status=status,
                ref=ref,
                updated_at=now,
                pid=pid_val,
                lease_minutes=lease_val,
                heartbeat_file=hb_val,
            )
            node.async_handles.append(h)
            node.updated_at = now
            self.store.save(doc, event={"type": "handle_add", "node_id": node_id, "handle_id": handle_id, "status": status})
            return h

    @staticmethod
    def _default_run_label(cmd: list[str]) -> str:
        """Build a safe single-line handle label without dumping raw inline scripts."""
        if not cmd:
            return "managed-command"
        exe = Path(cmd[0]).name or cmd[0]
        inline_shells = {"bash", "sh", "zsh", "dash", "ksh", "python", "python3"}
        if exe in inline_shells and len(cmd) >= 2 and cmd[1] in ("-c", "-lc"):
            return f"{exe} {cmd[1]} <inline script>"
        joined = " ".join(part.replace("\n", " ").replace("\r", " ") for part in cmd)
        collapsed = " ".join(joined.split())
        return collapsed[:80] or exe

    def run_managed_command(
        self,
        node_id: str,
        handle_id: str,
        command: list[str],
        *,
        kind: str = "experiment",
        label: str = "",
        ref: str = "",
        lease_minutes: int | None = None,
        heartbeat_file: str | None = None,
    ) -> int:
        """Spawn a child process, atomically bind its OS PID to a handle, and finalize in finally."""
        cmd = [str(x) for x in command]
        if not cmd:
            raise ValueError("command must be non-empty")
        hid = handle_id.strip()
        if not hid:
            raise ValueError("handle_id must be non-empty")
        hkind = kind.strip() or "experiment"
        hlabel = " ".join(label.strip().split())[:120] if label.strip() else self._default_run_label(cmd)
        href = ref.strip()
        lease_val = self._opt_positive_int("lease_minutes", lease_minutes)
        hb_val = heartbeat_file.strip() if heartbeat_file and heartbeat_file.strip() else None

        doc = self.store.load()
        node = self._require(doc, node_id)
        if node.status in TERMINAL_STATUSES:
            raise ValueError(f"Cannot run managed command on terminal node {node_id} ({node.status})")

        try:
            proc = subprocess.Popen(cmd)
        except OSError as exc:
            err_ref = f"{href} (spawn_error: {exc})" if href else f"spawn_error: {exc}"
            self.upsert_handle(
                node_id, hid, hkind, hlabel, status="failed", ref=err_ref,
                lease_minutes=lease_val, heartbeat_file=hb_val,
            )
            return 127

        self.claim_node(
            node_id, hid, hkind, hlabel, ref=href,
            pid=proc.pid, lease_minutes=lease_val, heartbeat_file=hb_val,
        )

        received_sig: list[int] = []
        is_main = threading.current_thread() is threading.main_thread()
        prev_handlers: dict[int, Any] = {}

        def _forward_signal(signum: int, _frame: Any) -> None:
            received_sig.append(signum)
            if proc.poll() is None:
                try:
                    proc.send_signal(signum)
                except ProcessLookupError:
                    pass

        if is_main:
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _forward_signal)

        try:
            while True:
                try:
                    proc.wait()
                    break
                except KeyboardInterrupt:
                    received_sig.append(signal.SIGINT)
                    if proc.poll() is None:
                        try:
                            proc.send_signal(signal.SIGINT)
                        except ProcessLookupError:
                            pass
        finally:
            if is_main:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            raw_rc = proc.returncode
            if raw_rc is None:
                exit_code = 128 + received_sig[-1] if received_sig else 1
            elif raw_rc < 0:
                exit_code = 128 + abs(raw_rc)
            else:
                exit_code = int(raw_rc)
            final_status = "done" if exit_code == 0 else "failed"
            tag = f"exit={exit_code}" if not received_sig else f"exit={exit_code},sig={received_sig[-1]}"
            final_ref = f"{href} ({tag})" if href else tag
            self.upsert_handle(
                node_id, hid, hkind, hlabel, status=final_status, ref=final_ref,
                pid=proc.pid, lease_minutes=lease_val, heartbeat_file=hb_val,
            )
        return exit_code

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

    def audit_health(
        self,
        *,
        max_handle_age_hours: float | None = None,
        orphan_minutes: float = 30.0,
        default_lease_minutes: float = 45.0,
        rearm_grace_minutes: float = 2.0,
        check_pids: bool = True,
    ) -> dict[str, Any]:
        """Mechanically inspect tree consistency, focus stack hygiene, OS/lease handle liveness & inbox."""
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
        fallback_lease = float(max_handle_age_hours) * 60.0 if max_handle_age_hours is not None else float(default_lease_minutes)
        for n in sorted(doc.nodes.values(), key=lambda x: x.id):
            if n.parent_id and n.parent_id not in doc.nodes:
                add_issue("error", "DANGLING_PARENT", n.id, f"Node {n.id} references missing parent {n.parent_id}.")
            elif n.parent_id and n.status not in TERMINAL_STATUSES:
                pnode = doc.nodes.get(n.parent_id)
                if pnode is not None and pnode.status in TERMINAL_STATUSES:
                    add_issue(
                        "warning",
                        "DONE_PARENT_WITH_ACTIVE_CHILD",
                        n.id,
                        f"Active node {n.id} ({n.status}) is parented under terminal node {pnode.id} ({pnode.status}); reparent under an active branch.",
                        parent_id=pnode.id,
                    )
            for dep in n.depends_on:
                if dep not in doc.nodes:
                    add_issue("error", "DANGLING_DEPENDENCY", n.id, f"Node {n.id} depends on missing node {dep}.")
            live_running_handles = 0
            unhealthy_running_handles = 0
            recent_clean_done = False
            for h in n.async_handles:
                if h.status == "done" and rearm_grace_minutes > 0:
                    try:
                        ht = dt.datetime.fromisoformat(h.updated_at.replace("Z", "+00:00"))
                        done_age = max(0.0, (now - ht).total_seconds() / 60.0)
                        if done_age <= rearm_grace_minutes:
                            recent_clean_done = True
                    except ValueError:
                        pass
                if h.status not in ("running", "waiting"):
                    continue
                if n.status in TERMINAL_STATUSES:
                    add_issue("warning", "RUNNING_HANDLE_ON_TERMINAL_NODE", n.id, f"Terminal node {n.id} ({n.status}) still holds active handle '{h.handle_id}' ({h.kind}).")
                    continue
                if h.status != "running":
                    continue
                lease_min = float(h.lease_minutes) if (h.lease_minutes is not None and h.lease_minutes > 0) else fallback_lease
                is_live = True
                if check_pids and h.pid is not None:
                    if not self._is_pid_alive(h.pid):
                        add_issue(
                            "warning",
                            "DEAD_PID_HANDLE",
                            n.id,
                            f"Handle '{h.handle_id}' on {n.id} has dead local pid={h.pid} (os.kill failed); run `tt doctor --fix` to reap.",
                            handle_id=h.handle_id,
                            pid=h.pid,
                        )
                        is_live = False
                if is_live and h.heartbeat_file:
                    hb_alive, hb_reason, hb_stale, hb_status = self._probe_heartbeat_file(
                        h.heartbeat_file, now, lease_min, h.updated_at
                    )
                    if not hb_alive:
                        extra: dict[str, Any] = {"handle_id": h.handle_id, "heartbeat_file": h.heartbeat_file}
                        if hb_stale is not None:
                            extra["stale_minutes"] = hb_stale
                        if hb_status is not None:
                            extra["heartbeat_status"] = hb_status
                        add_issue(
                            "warning",
                            "STALE_HANDLE",
                            n.id,
                            f"Handle '{h.handle_id}' on {n.id} failed heartbeat probe ({hb_reason}).",
                            **extra,
                        )
                        is_live = False
                elif is_live and (h.pid is None or not check_pids) and h.kind != "cron" and lease_min > 0:
                    try:
                        ht = dt.datetime.fromisoformat(h.updated_at.replace("Z", "+00:00"))
                        age_min = max(0.0, (now - ht).total_seconds() / 60.0)
                        if age_min > lease_min:
                            add_issue(
                                "warning",
                                "STALE_HANDLE",
                                n.id,
                                f"Handle '{h.handle_id}' on {n.id} exceeded lease ({age_min:.1f}m > {lease_min:.0f}m) without PID/heartbeat.",
                                handle_id=h.handle_id,
                                stale_minutes=round(age_min, 1),
                                lease_minutes=lease_min,
                            )
                            is_live = False
                    except ValueError:
                        pass
                if is_live:
                    live_running_handles += 1
                else:
                    unhealthy_running_handles += 1
            if n.status == "in_progress" and n.id not in parent_ids:
                if live_running_handles == 0:
                    age_min = None
                    try:
                        ut = dt.datetime.fromisoformat(n.updated_at.replace("Z", "+00:00"))
                        age_min = max(0.0, (now - ut).total_seconds() / 60.0)
                    except ValueError:
                        age_min = None
                    in_rearm_grace = (
                        recent_clean_done
                        and unhealthy_running_handles == 0
                        and rearm_grace_minutes > 0
                        and age_min is not None
                        and age_min <= rearm_grace_minutes
                    )
                    if in_rearm_grace:
                        continue
                    if age_min is not None and orphan_minutes >= 0 and age_min >= orphan_minutes:
                        add_issue(
                            "warning",
                            "ORPHAN_ACTIVE_TASK",
                            n.id,
                            f"[STALE {age_min:.0f}m] Leaf node {n.id} is in_progress without any live running handle; run `tt claim` or pause/done.",
                            stale_minutes=round(age_min, 1),
                        )
                    else:
                        age_s = f" ({age_min:.0f}m)" if age_min is not None else ""
                        add_issue(
                            "warning",
                            "ORPHAN_ACTIVE_TASK",
                            n.id,
                            f"Leaf node {n.id} is in_progress without any live running handle{age_s}; run `tt claim` or pause/done.",
                        )

        for note in doc.human_inbox:
            if not note.text.strip():
                add_issue("warning", "EMPTY_HUMAN_NOTE", note.node_id or "ROOT", f"Human Inbox note {note.note_id} has empty text.")

        err_cnt = sum(1 for x in issues if x["severity"] == "error")
        warn_cnt = sum(1 for x in issues if x["severity"] != "error")
        return {"ok": err_cnt == 0, "error_count": err_cnt, "warning_count": warn_cnt, "issues": issues}

    def repair_health(
        self,
        *,
        drop_empty_acked_notes: bool = True,
        reap_dead_pids: bool = True,
        fix_suspended_stack_status: bool = True,
    ) -> dict[str, Any]:
        """Auto-repair safe invariants (prune terminal stack frames, restore suspended frames, blank notes & dead-PID handles)."""
        with self.store.lock():
            doc = self.store.load()
            pruned_frames = self._prune_focus_stack(doc)
            fixed_suspended_frames: list[str] = []
            if fix_suspended_stack_status:
                now_fix = utc_now()
                for f in doc.focus_stack:
                    if f.node_id == doc.active_node_id:
                        continue
                    fn = doc.nodes.get(f.node_id)
                    if fn is not None and fn.status == "in_progress":
                        fn.status = "preempted"
                        fn.updated_at = now_fix
                        fixed_suspended_frames.append(fn.id)
            dropped_notes: list[str] = []
            if drop_empty_acked_notes:
                kept_notes: list[HumanNote] = []
                for note in doc.human_inbox:
                    if note.acked and not note.text.strip():
                        dropped_notes.append(note.note_id)
                    else:
                        kept_notes.append(note)
                doc.human_inbox = kept_notes
            reaped_handles: list[dict[str, Any]] = []
            if reap_dead_pids:
                now = utc_now()
                reap_note = "auto-reaped: local pid exited"
                for n in sorted(doc.nodes.values(), key=lambda x: x.id):
                    node_touched = False
                    for h in n.async_handles:
                        if h.status == "running" and h.pid is not None and not self._is_pid_alive(h.pid):
                            h.status = "failed"
                            if reap_note not in h.ref:
                                h.ref = f"{h.ref} ({reap_note})" if h.ref else reap_note
                            h.updated_at = now
                            node_touched = True
                            reaped_handles.append({"node_id": n.id, "handle_id": h.handle_id, "pid": h.pid})
                    if node_touched:
                        n.updated_at = now
            if pruned_frames or fixed_suspended_frames or dropped_notes or reaped_handles:
                self.store.save(
                    doc,
                    event={
                        "type": "doctor_repair",
                        "pruned_frames": pruned_frames,
                        "fixed_suspended_frames": fixed_suspended_frames,
                        "dropped_notes": dropped_notes,
                        "reaped_handles": reaped_handles,
                    },
                )
            return {
                "pruned_frames": pruned_frames,
                "fixed_suspended_frames": fixed_suspended_frames,
                "dropped_notes": dropped_notes,
                "reaped_handles": reaped_handles,
            }

    # --- Generic 0-Token Event Watcher (`tt watch`) ------------------------

    @staticmethod
    def alert_fingerprint(text: str) -> str:
        """Compute a stable 16-hex SHA-256 fingerprint (ignoring PID & elapsed minute/hour ticks)."""
        normalized = re.sub(r"\bpid=\d+\b", "pid=N", text.strip())
        normalized = re.sub(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?([mh])(?![A-Za-z0-9_])", r"N\1", normalized)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    def collect_watch_alerts(
        self,
        *,
        extra_alert_cmd: str = "",
        default_lease_minutes: float = 45.0,
        orphan_minutes: float = 30.0,
        rearm_grace_minutes: float = 2.0,
        check_pids: bool = True,
    ) -> list[str]:
        """Collect concise domain-agnostic alerts (inbox, dead PID, stale/orphan, optional hook)."""
        alerts: list[str] = []
        unread = self.list_human_notes(unread_only=True)
        if unread:
            preview = "; ".join(f"[{n.note_id}@{n.node_id or 'ROOT'}] {n.text[:60]}" for n in unread[:2])
            extra_cnt = f" (+{len(unread) - 2} more)" if len(unread) > 2 else ""
            alerts.append(f"- Unread Human Inbox ({len(unread)}): {preview}{extra_cnt}")
        health = self.audit_health(
            orphan_minutes=orphan_minutes,
            default_lease_minutes=default_lease_minutes,
            rearm_grace_minutes=rearm_grace_minutes,
            check_pids=check_pids,
        )
        dead_pids = [it for it in health["issues"] if it.get("code") == "DEAD_PID_HANDLE"]
        if dead_pids:
            parts = [f"{it['node_id']}:{it.get('handle_id', '?')}(pid={it.get('pid', '?')})" for it in dead_pids[:4]]
            extra = f" (+{len(dead_pids) - 4} more)" if len(dead_pids) > 4 else ""
            alerts.append(f"- DEAD_PID_HANDLE ({len(dead_pids)}): {', '.join(parts)}{extra} — run `tt doctor --fix`")
        stale = [it for it in health["issues"] if it.get("code") == "STALE_HANDLE"]
        if stale:
            parts = [
                f"{it['node_id']}:{it.get('handle_id', '?')}({int(round(it['stale_minutes']))}m)"
                if "stale_minutes" in it else f"{it['node_id']}:{it.get('handle_id', '?')}"
                for it in stale[:4]
            ]
            extra = f" (+{len(stale) - 4} more)" if len(stale) > 4 else ""
            alerts.append(f"- STALE_HANDLE ({len(stale)}): {', '.join(parts)}{extra}")
        orphans = [it for it in health["issues"] if it.get("code") == "ORPHAN_ACTIVE_TASK"]
        if orphans:
            parts = [
                f"{it['node_id']}({int(round(it['stale_minutes']))}m)" if "stale_minutes" in it else it["node_id"]
                for it in orphans[:4]
            ]
            extra = f" (+{len(orphans) - 4} more)" if len(orphans) > 4 else ""
            alerts.append(f"- ORPHAN_ACTIVE_TASK ({len(orphans)}): {', '.join(parts)}{extra}")
        cmd = (extra_alert_cmd or "").strip()
        if cmd:
            try:
                res = subprocess.run(
                    cmd,
                    shell=True,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                extra_out = (res.stdout or "").strip()
                if extra_out:
                    for ln in extra_out.splitlines():
                        s = ln.strip()
                        if s and s not in alerts:
                            alerts.append(s)
            except Exception as exc:
                alerts.append(f"- EXTRA_ALERT_CMD_ERROR: {exc}")
        return alerts

    def watch_alerts(
        self,
        *,
        interval: float = 30.0,
        max_seconds: float = 1200.0,
        extra_alert_cmd: str = "",
        ignore_fingerprint: str = "",
        default_lease_minutes: float = 45.0,
        orphan_minutes: float = 30.0,
        rearm_grace_minutes: float = 2.0,
        check_pids: bool = True,
    ) -> dict[str, Any]:
        """Block at 0 LLM tokens until a new alert arrives or `max_seconds` expires (WATCH_REARM)."""
        ignore_fp = (ignore_fingerprint or "").strip()
        poll_interval = max(0.05, float(interval))
        deadline = time.monotonic() + max(0.0, float(max_seconds))
        stop_flag = [False]
        is_main = threading.current_thread() is threading.main_thread()
        prev_handlers: dict[int, Any] = {}

        def _on_stop(_signum: int, _frame: Any) -> None:
            stop_flag[0] = True

        if is_main:
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_stop)
        try:
            while not stop_flag[0]:
                alerts = self.collect_watch_alerts(
                    extra_alert_cmd=extra_alert_cmd,
                    default_lease_minutes=default_lease_minutes,
                    orphan_minutes=orphan_minutes,
                    rearm_grace_minutes=rearm_grace_minutes,
                    check_pids=check_pids,
                )
                if alerts:
                    text = "[Task-Tree Watch Alert]\n" + "\n".join(alerts)
                    fp = self.alert_fingerprint(text)
                    if not ignore_fp or fp != ignore_fp:
                        return {"triggered": True, "fingerprint": fp, "text": text, "alerts": alerts}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(poll_interval, remaining))
        finally:
            if is_main:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)
        return {"triggered": False, "fingerprint": "", "text": "WATCH_REARM", "alerts": []}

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
            {
                "node_id": n.id,
                "node_title": n.title,
                "handle_id": h.handle_id,
                "kind": h.kind,
                "label": h.label,
                "status": h.status,
                "ref": h.ref,
                "pid": h.pid,
                "lease_minutes": h.lease_minutes,
                "heartbeat_file": h.heartbeat_file,
                "updated_at": h.updated_at,
            }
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
                meta_parts: list[str] = []
                if h.get("pid") is not None:
                    meta_parts.append(f"pid={h['pid']}")
                if h.get("lease_minutes") is not None:
                    meta_parts.append(f"lease={h['lease_minutes']}m")
                if h.get("heartbeat_file"):
                    meta_parts.append("hb")
                meta_s = f" [{' '.join(meta_parts)}]" if meta_parts else ""
                lines.append(f"- `{h['handle_id']}` [{h['kind']}:{h['status']}]{meta_s} on `{h['node_id']}` — {h['label']} ({h['ref']})")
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
