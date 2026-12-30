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
VALID_CHECK_STATUSES = ("pending", "pass", "fixed", "deferred", "fail")
RESOLVED_CHECK_STATUSES = frozenset({"pass", "fixed", "deferred"})
VALID_INBOX_ACTIONS = ("comment", "reprioritize", "pause", "resume", "redirect")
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
class CheckItem:
    """Generic structured checklist item on a TaskNode (powers review/audit/release gates)."""

    key: str
    label: str
    status: str = "pending"  # pending | pass | fixed | deferred | fail
    note: str = ""
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CheckItem":
        return cls(
            key=str(d["key"]),
            label=str(d.get("label") or d["key"]),
            status=str(d.get("status", "pending")),
            note=str(d.get("note", "")),
            updated_at=str(d.get("updated_at") or utc_now()),
        )


@dataclass
class AsyncHandle:
    """Generic external long-running job handle (CI run, experiment, PR review, cron)."""

    handle_id: str
    kind: str  # e.g. "experiment", "pr", "cron", "subagent", "ci"
    label: str
    status: str = "running"  # running | waiting | done | failed
    ref: str = ""
    updated_at: str = field(default_factory=utc_now)
    pid: int | None = None
    lease_minutes: int | None = None
    heartbeat_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def _opt_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, int):
            return val
        s = str(val).strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AsyncHandle":
        hb = d.get("heartbeat_file")
        hb_str = str(hb).strip() if hb is not None else ""
        return cls(
            handle_id=str(d["handle_id"]),
            kind=str(d.get("kind", "job")),
            label=str(d.get("label", "")),
            status=str(d.get("status", "running")),
            ref=str(d.get("ref", "")),
            updated_at=str(d.get("updated_at") or utc_now()),
            pid=cls._opt_int(d.get("pid")),
            lease_minutes=cls._opt_int(d.get("lease_minutes")),
            heartbeat_file=hb_str or None,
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
    target_agent_id: str = ""
    target_agent_name: str = ""
    routed_claimed_by: str = ""
    routed_claimed_at: str = ""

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
            target_agent_id=str(d.get("target_agent_id", "")),
            target_agent_name=str(d.get("target_agent_name", "")),
            routed_claimed_by=str(d.get("routed_claimed_by", "")),
            routed_claimed_at=str(d.get("routed_claimed_at", "")),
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
    checklist: list[CheckItem] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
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
            checklist=[CheckItem.from_dict(x) for x in d.get("checklist", [])],
            depends_on=[str(x) for x in d.get("depends_on", [])],
            tags=[str(x) for x in d.get("tags", [])],
            metadata=dict(d.get("metadata") or {}),
            checkpoint=Checkpoint.from_dict(d.get("checkpoint")),
            evidence=[EvidenceItem.from_dict(x) for x in d.get("evidence", [])],
            async_handles=[AsyncHandle.from_dict(x) for x in d.get("async_handles", [])],
            blocked_reason=str(d.get("blocked_reason", "")),
            created_at=str(d.get("created_at") or utc_now()),
            updated_at=str(d.get("updated_at") or utc_now()),
        )
