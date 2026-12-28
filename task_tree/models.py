# SPDX-License-Identifier: Apache-2.0
"""Core data models for Task-Tree-For-Agent-And-Human (pure Python stdlib)."""
from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = "1.1.0"

VALID_STATUSES = (
    "pending",
    "in_progress",
    "preempted",
    "blocked",
    "paused",
    "done",
    "cancelled",
)
VALID_PRIORITIES = ("P0", "P1", "P2", "P3")
VALID_RESOURCE_STATUSES = ("idle", "excluded", "maintenance")
VALID_AUDIT_ITEM_STATUSES = ("pass", "fixed", "deferred", "fail")
TERMINAL_STATUSES = {"done", "cancelled"}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class Checkpoint:
    """Snapshot saved automatically when a task is preempted, paused, or checkpointed."""

    summary: str = ""
    next_action: str = ""
    artifacts: list[str] = field(default_factory=list)
    saved_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Checkpoint | None":
        if not d:
            return None
        return cls(
            summary=str(d.get("summary", "")),
            next_action=str(d.get("next_action", "")),
            artifacts=[str(x) for x in d.get("artifacts", [])],
            saved_at=str(d.get("saved_at") or utc_now()),
        )


@dataclass
class AsyncHandle:
    """External long-running job handle (CI run, GPU/NPU job, PR review, cron)."""

    handle_id: str
    kind: str  # e.g. "experiment", "pr", "cron", "subagent", "ci"
    label: str
    status: str = "running"  # running | waiting | done | failed
    ref: str = ""
    resource: str = ""  # optional bound slot/machine id for parallel conflict guards
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AsyncHandle":
        return cls(
            handle_id=str(d["handle_id"]),
            kind=str(d.get("kind", "job")),
            label=str(d.get("label", "")),
            status=str(d.get("status", "running")),
            ref=str(d.get("ref", "")),
            resource=str(d.get("resource", "")),
            updated_at=str(d.get("updated_at") or utc_now()),
        )


@dataclass
class ResourceSlot:
    """Execution slot (e.g., GPU/NPU node, CI runner, testbed) for parallel dispatch & exclusion guards."""

    resource_id: str
    group: str = "default"
    status: str = "idle"  # idle | excluded | maintenance
    note: str = ""
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ResourceSlot":
        return cls(
            resource_id=str(d["resource_id"]),
            group=str(d.get("group", "default")),
            status=str(d.get("status", "idle")),
            note=str(d.get("note", "")),
            updated_at=str(d.get("updated_at") or utc_now()),
        )


@dataclass
class AuditPolicy:
    """Recurring self-audit cadence and mandatory checklist dimensions."""

    name: str = "Periodic Self-Audit"
    enabled: bool = False
    every_n_done: int = 5
    every_hours: float = 12.0
    dimensions: list[str] = field(default_factory=list)
    required_command: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "AuditPolicy | None":
        if not d:
            return None
        return cls(
            name=str(d.get("name", "Periodic Self-Audit")),
            enabled=bool(d.get("enabled", False)),
            every_n_done=max(1, int(d.get("every_n_done", 5))),
            every_hours=max(0.5, float(d.get("every_hours", 12.0))),
            dimensions=[str(x) for x in d.get("dimensions", []) if str(x).strip()],
            required_command=str(d.get("required_command", "")),
        )


@dataclass
class AuditRecord:
    """Completed self-audit evidence record tied to all required checklist dimensions."""

    audit_id: str
    node_id: str
    completed_at: str = field(default_factory=utc_now)
    done_count_at_audit: int = 0
    verdict: str = "PASS"
    report_path: str = ""
    summary: str = ""
    checks: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AuditRecord":
        raw_checks = d.get("checks") or {}
        checks = {
            str(k): {
                "status": str((v or {}).get("status", "pass")),
                "finding": str((v or {}).get("finding", "")),
            }
            for k, v in raw_checks.items()
        }
        return cls(
            audit_id=str(d["audit_id"]),
            node_id=str(d.get("node_id", "")),
            completed_at=str(d.get("completed_at") or utc_now()),
            done_count_at_audit=int(d.get("done_count_at_audit", 0)),
            verdict=str(d.get("verdict", "PASS")),
            report_path=str(d.get("report_path", "")),
            summary=str(d.get("summary", "")),
            checks=checks,
        )


@dataclass
class EvidenceItem:
    """Verifiable proof attached when completing or updating a task node."""

    note: str
    ref: str = ""
    added_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EvidenceItem":
        return cls(
            note=str(d.get("note", "")),
            ref=str(d.get("ref", "")),
            added_at=str(d.get("added_at") or utc_now()),
        )


@dataclass
class HumanNote:
    """Asynchronous annotation left by a human via Web UI or CLI for the agent."""

    note_id: str
    node_id: str
    author: str
    text: str
    action: str = "comment"  # comment | reprioritize | pause | resume | redirect
    acked: bool = False
    created_at: str = field(default_factory=utc_now)
    acked_at: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "HumanNote":
        return cls(
            note_id=str(d["note_id"]),
            node_id=str(d.get("node_id", "")),
            author=str(d.get("author", "human")),
            text=str(d.get("text", "")),
            action=str(d.get("action", "comment")),
            acked=bool(d.get("acked", False)),
            created_at=str(d.get("created_at") or utc_now()),
            acked_at=str(d.get("acked_at", "")),
        )


@dataclass
class FocusFrame:
    """One frame on the Focus/Interrupt preemption stack."""

    node_id: str
    reason: str = ""
    pushed_at: str = field(default_factory=utc_now)
    preempted_node_id: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FocusFrame":
        return cls(
            node_id=str(d["node_id"]),
            reason=str(d.get("reason", "")),
            pushed_at=str(d.get("pushed_at") or utc_now()),
            preempted_node_id=str(d.get("preempted_node_id", "")),
        )


@dataclass
class TaskNode:
    id: str
    title: str
    parent_id: str | None = None
    status: str = "pending"
    priority: str = "P1"
    owner: str = "agent"  # agent | human | shared
    summary: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    checkpoint: Checkpoint | None = None
    evidence: list[EvidenceItem] = field(default_factory=list)
    async_handles: list[AsyncHandle] = field(default_factory=list)
    blocked_reason: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TaskNode":
        return cls(
            id=str(d["id"]),
            title=str(d["title"]),
            parent_id=d.get("parent_id"),
            status=str(d.get("status", "pending")),
            priority=str(d.get("priority", "P1")),
            owner=str(d.get("owner", "agent")),
            summary=str(d.get("summary", "")),
            acceptance_criteria=[str(x) for x in d.get("acceptance_criteria", [])],
            depends_on=[str(x) for x in d.get("depends_on", [])],
            tags=[str(x) for x in d.get("tags", [])],
            checkpoint=Checkpoint.from_dict(d.get("checkpoint")),
            evidence=[EvidenceItem.from_dict(x) for x in d.get("evidence", [])],
            async_handles=[AsyncHandle.from_dict(x) for x in d.get("async_handles", [])],
            blocked_reason=str(d.get("blocked_reason", "")),
            created_at=str(d.get("created_at") or utc_now()),
            updated_at=str(d.get("updated_at") or utc_now()),
        )
