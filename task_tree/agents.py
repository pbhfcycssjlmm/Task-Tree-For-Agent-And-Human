# SPDX-License-Identifier: Apache-2.0
"""Cross-process locked Agent registry, routing engine, event bus & Antigravity discovery."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .annotations import normalize_page_path
from .models import utc_now
from .store import DEFAULT_DIRNAME, TREE_FILENAME, TreeStore, is_pid_alive

AGENTS_SCHEMA_VERSION = "1.0.0"
AGENTS_FILENAME = "agents.json"
AGENTS_LOCK_FILENAME = ".agents.lock"

AGENT_EVENTS_SCHEMA_VERSION = "1.0.0"
AGENT_EVENTS_FILENAME = "agent_events.json"
AGENT_EVENTS_LOCK_FILENAME = ".agent_events.lock"

VALID_AGENT_KINDS = ("coordinator", "standalone", "swarm_worker", "external")
VALID_AGENT_RUNTIMES = ("antigravity", "cli", "other")
VALID_AGENT_STATUSES = ("online", "idle", "offline", "discovered")
VALID_EVENT_KINDS = ("handoff", "request", "notify", "feedback")
VALID_EVENT_STATUSES = ("pending", "claimed", "done", "failed")


def normalize_doc_prefix(prefix: str) -> str:
    """Normalize a document route prefix by stripping leading slashes and redundant segments."""
    raw = str(prefix or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw:
        return ""
    trailing_slash = raw.endswith("/")
    rel = raw.lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise PermissionError(f"Path traversal rejected in doc prefix: {prefix!r}")
    if not parts:
        return ""
    norm = "/".join(parts)
    return f"{norm}/" if trailing_slash else norm


def _dedupe_str_list(items: Iterable[str] | None, *, normalizer: Callable[[str], str] | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        val = normalizer(str(raw)) if normalizer is not None else str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out


def _opt_pid(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    s = str(val).strip()
    if not s:
        return None
    try:
        iv = int(s)
        return iv if iv > 0 else None
    except ValueError:
        return None


def _resolve_data_dir(root: Path | str | TreeStore) -> Path:
    if isinstance(root, TreeStore):
        return root.data_dir
    p = Path(root).resolve()
    if p.name in (TREE_FILENAME, AGENTS_FILENAME, AGENT_EVENTS_FILENAME):
        return p.parent
    if (
        p.name == DEFAULT_DIRNAME
        or (p / TREE_FILENAME).exists()
        or (p / AGENTS_FILENAME).exists()
        or (p / AGENT_EVENTS_FILENAME).exists()
    ):
        return p
    return p / DEFAULT_DIRNAME


@dataclass
class AgentRecord:
    """Unified managed or auto-discovered agent entry."""

    agent_id: str
    display_name: str = ""
    kind: str = "standalone"
    runtime: str = "other"
    conversation_id: str = ""
    parent_conversation_id: str = ""
    project_id: str = ""
    role: str = ""
    model: str = ""
    owned_nodes: list[str] = field(default_factory=list)
    owned_doc_prefixes: list[str] = field(default_factory=list)
    is_default_coordinator: bool = False
    capabilities: list[str] = field(default_factory=list)
    managed: bool = True
    status: str = "online"
    run_state: str = ""
    watcher_pid: int | None = None
    watcher_heartbeat_at: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    last_seen_at: str = field(default_factory=utc_now)

    def to_dict(self, *, include_runtime_fields: bool = False) -> dict[str, Any]:
        d = asdict(self)
        if include_runtime_fields:
            d["watcher_alive"] = bool(self.watcher_pid and is_pid_alive(self.watcher_pid))
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AgentRecord":
        aid = str(d["agent_id"]).strip()
        return cls(
            agent_id=aid,
            display_name=str(d.get("display_name") or aid),
            kind=str(d.get("kind") or "standalone"),
            runtime=str(d.get("runtime") or "other"),
            conversation_id=str(d.get("conversation_id") or ""),
            parent_conversation_id=str(d.get("parent_conversation_id") or ""),
            project_id=str(d.get("project_id") or ""),
            role=str(d.get("role") or ""),
            model=str(d.get("model") or ""),
            owned_nodes=_dedupe_str_list(d.get("owned_nodes")),
            owned_doc_prefixes=_dedupe_str_list(d.get("owned_doc_prefixes"), normalizer=normalize_doc_prefix),
            is_default_coordinator=bool(d.get("is_default_coordinator", False)),
            capabilities=_dedupe_str_list(d.get("capabilities")),
            managed=bool(d.get("managed", True)),
            status=str(d.get("status") or ("online" if d.get("managed", True) else "discovered")),
            run_state=str(d.get("run_state") or ""),
            watcher_pid=_opt_pid(d.get("watcher_pid")),
            watcher_heartbeat_at=str(d.get("watcher_heartbeat_at") or ""),
            created_at=str(d.get("created_at") or utc_now()),
            updated_at=str(d.get("updated_at") or utc_now()),
            last_seen_at=str(d.get("last_seen_at") or utc_now()),
        )


class _LockedJsonFile:
    """Shared flock + atomic write-replace base for agents and event bus stores."""

    def __init__(self, data_dir: Path, filename: str, lock_filename: str, tmp_prefix: str) -> None:
        self.data_dir = data_dir
        self.file_path = self.data_dir / filename
        self.lock_path = self.data_dir / lock_filename
        self._tmp_prefix = tmp_prefix
        self._thread_lock = threading.RLock()
        self._lock_depth = 0

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        with self._thread_lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            fh = None
            if self._lock_depth == 0 and fcntl is not None:
                fh = self.lock_path.open("a+", encoding="utf-8")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
                if fh is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()

    def _atomic_write_json(self, obj: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=self._tmp_prefix, suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.file_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


class AgentStore(_LockedJsonFile):
    """Atomic, flock-serialized persistence for `<root>/agents.json`."""

    def __init__(self, root: Path | str | TreeStore) -> None:
        super().__init__(_resolve_data_dir(root), AGENTS_FILENAME, AGENTS_LOCK_FILENAME, ".agents_")
        self.agents_path = self.file_path

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.file_path.exists():
            return {"schema_version": AGENTS_SCHEMA_VERSION, "updated_at": utc_now(), "agents": []}
        raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        agents = [AgentRecord.from_dict(x) for x in raw.get("agents", [])]
        return {
            "schema_version": str(raw.get("schema_version") or AGENTS_SCHEMA_VERSION),
            "updated_at": str(raw.get("updated_at") or utc_now()),
            "agents": agents,
        }

    def _save_unlocked(self, doc: dict[str, Any]) -> None:
        self._atomic_write_json(
            {
                "schema_version": AGENTS_SCHEMA_VERSION,
                "updated_at": utc_now(),
                "agents": [a.to_dict(include_runtime_fields=False) for a in doc["agents"]],
            }
        )

    def list(self, *, managed_only: bool = False) -> list[dict[str, Any]]:
        with self.lock():
            doc = self._load_unlocked()
            out: list[dict[str, Any]] = []
            for ag in doc["agents"]:
                if managed_only and not ag.managed:
                    continue
                out.append(ag.to_dict(include_runtime_fields=True))
            return out

    def get(self, agent_id: str) -> dict[str, Any] | None:
        aid = str(agent_id or "").strip()
        if not aid:
            return None
        with self.lock():
            doc = self._load_unlocked()
            for ag in doc["agents"]:
                if ag.agent_id == aid:
                    return ag.to_dict(include_runtime_fields=True)
            return None

    def summary(self) -> dict[str, int]:
        agents = self.list()
        managed = sum(1 for a in agents if a.get("managed"))
        discovered = len(agents) - managed
        alive = sum(1 for a in agents if a.get("watcher_alive"))
        return {"total": len(agents), "managed": managed, "discovered": discovered, "watcher_alive": alive}

    def upsert(
        self,
        agent_id: str,
        *,
        display_name: str = "",
        kind: str = "standalone",
        runtime: str = "other",
        conversation_id: str = "",
        parent_conversation_id: str = "",
        project_id: str = "",
        role: str = "",
        model: str = "",
        owned_nodes: Iterable[str] | None = None,
        owned_doc_prefixes: Iterable[str] | None = None,
        is_default_coordinator: bool = False,
        capabilities: Iterable[str] | None = None,
        managed: bool = True,
        status: str = "",
        run_state: str = "",
        watcher_pid: int | None = None,
    ) -> dict[str, Any]:
        aid = str(agent_id or "").strip()
        if not aid:
            raise ValueError("agent_id is required")
        if kind not in VALID_AGENT_KINDS:
            raise ValueError(f"Invalid agent kind {kind!r}; expected {VALID_AGENT_KINDS}")
        if runtime not in VALID_AGENT_RUNTIMES:
            raise ValueError(f"Invalid agent runtime {runtime!r}; expected {VALID_AGENT_RUNTIMES}")
        eff_status = str(status or ("online" if managed else "discovered")).strip()
        if eff_status not in VALID_AGENT_STATUSES:
            raise ValueError(f"Invalid agent status {eff_status!r}; expected {VALID_AGENT_STATUSES}")
        norm_nodes = _dedupe_str_list(owned_nodes)
        norm_docs = _dedupe_str_list(owned_doc_prefixes, normalizer=normalize_doc_prefix)
        norm_caps = _dedupe_str_list(capabilities)
        conv_clean = str(conversation_id or "").strip()
        now = utc_now()
        with self.lock():
            doc = self._load_unlocked()
            existing = next((a for a in doc["agents"] if a.agent_id == aid), None)
            merged_run_state = str(run_state or "").strip()
            merged_project_id = str(project_id or "").strip()
            merged_parent_cid = str(parent_conversation_id or "").strip()
            if managed and conv_clean:
                kept: list[AgentRecord] = []
                for a in doc["agents"]:
                    if not a.managed and a.conversation_id == conv_clean and a.agent_id != aid:
                        if not merged_run_state and a.run_state:
                            merged_run_state = a.run_state
                        if not merged_project_id and a.project_id:
                            merged_project_id = a.project_id
                        if not merged_parent_cid and a.parent_conversation_id:
                            merged_parent_cid = a.parent_conversation_id
                        continue
                    kept.append(a)
                doc["agents"] = kept
            if is_default_coordinator:
                for other in doc["agents"]:
                    if other.agent_id != aid:
                        other.is_default_coordinator = False
            if existing is None:
                rec = AgentRecord(
                    agent_id=aid,
                    display_name=str(display_name or aid).strip() or aid,
                    kind=kind,
                    runtime=runtime,
                    conversation_id=conv_clean,
                    parent_conversation_id=merged_parent_cid,
                    project_id=merged_project_id,
                    role=str(role or "").strip(),
                    model=str(model or "").strip(),
                    owned_nodes=norm_nodes,
                    owned_doc_prefixes=norm_docs,
                    is_default_coordinator=bool(is_default_coordinator),
                    capabilities=norm_caps,
                    managed=bool(managed),
                    status=eff_status,
                    run_state=merged_run_state,
                    watcher_pid=_opt_pid(watcher_pid),
                    watcher_heartbeat_at=now if _opt_pid(watcher_pid) else "",
                    created_at=now,
                    updated_at=now,
                    last_seen_at=now,
                )
                doc["agents"].append(rec)
            else:
                if str(display_name or "").strip():
                    existing.display_name = str(display_name).strip()
                existing.kind = kind
                existing.runtime = runtime
                if conv_clean:
                    existing.conversation_id = conv_clean
                if merged_parent_cid:
                    existing.parent_conversation_id = merged_parent_cid
                if merged_project_id:
                    existing.project_id = merged_project_id
                if str(role or "").strip():
                    existing.role = str(role).strip()
                if str(model or "").strip():
                    existing.model = str(model).strip()
                if owned_nodes is not None:
                    existing.owned_nodes = norm_nodes
                if owned_doc_prefixes is not None:
                    existing.owned_doc_prefixes = norm_docs
                existing.is_default_coordinator = bool(is_default_coordinator)
                if capabilities is not None:
                    existing.capabilities = norm_caps
                existing.managed = bool(managed)
                existing.status = eff_status
                if merged_run_state:
                    existing.run_state = merged_run_state
                if _opt_pid(watcher_pid) is not None:
                    existing.watcher_pid = _opt_pid(watcher_pid)
                    existing.watcher_heartbeat_at = now
                existing.updated_at = now
                existing.last_seen_at = now
                rec = existing
            self._save_unlocked(doc)
            return rec.to_dict(include_runtime_fields=True)

    def bind(
        self,
        agent_id: str,
        *,
        owned_nodes: Iterable[str] | None = None,
        owned_doc_prefixes: Iterable[str] | None = None,
        managed: bool | None = None,
        is_default_coordinator: bool | None = None,
        display_name: str | None = None,
        role: str | None = None,
        model: str | None = None,
        status: str | None = None,
        kind: str | None = None,
        runtime: str | None = None,
        conversation_id: str | None = None,
        capabilities: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        aid = str(agent_id or "").strip()
        if kind is not None and kind not in VALID_AGENT_KINDS:
            raise ValueError(f"Invalid agent kind {kind!r}; expected {VALID_AGENT_KINDS}")
        if runtime is not None and runtime not in VALID_AGENT_RUNTIMES:
            raise ValueError(f"Invalid agent runtime {runtime!r}; expected {VALID_AGENT_RUNTIMES}")
        if status is not None and status not in VALID_AGENT_STATUSES:
            raise ValueError(f"Invalid agent status {status!r}; expected {VALID_AGENT_STATUSES}")
        norm_nodes = _dedupe_str_list(owned_nodes) if owned_nodes is not None else None
        norm_docs = (
            _dedupe_str_list(owned_doc_prefixes, normalizer=normalize_doc_prefix)
            if owned_doc_prefixes is not None
            else None
        )
        norm_caps = _dedupe_str_list(capabilities) if capabilities is not None else None
        with self.lock():
            doc = self._load_unlocked()
            rec = next((a for a in doc["agents"] if a.agent_id == aid), None)
            if rec is None:
                raise KeyError(f"Agent not found: {aid}")
            if is_default_coordinator is True:
                for other in doc["agents"]:
                    if other.agent_id != aid:
                        other.is_default_coordinator = False
            if norm_nodes is not None:
                rec.owned_nodes = norm_nodes
            if norm_docs is not None:
                rec.owned_doc_prefixes = norm_docs
            if managed is not None:
                rec.managed = bool(managed)
                if rec.managed and rec.status == "discovered" and status is None:
                    rec.status = "online"
            if is_default_coordinator is not None:
                rec.is_default_coordinator = bool(is_default_coordinator)
            if display_name is not None:
                rec.display_name = str(display_name).strip() or rec.agent_id
            if role is not None:
                rec.role = str(role).strip()
            if model is not None:
                rec.model = str(model).strip()
            if status is not None:
                rec.status = status
            if kind is not None:
                rec.kind = kind
            if runtime is not None:
                rec.runtime = runtime
            if conversation_id is not None:
                rec.conversation_id = str(conversation_id).strip()
            if norm_caps is not None:
                rec.capabilities = norm_caps
            rec.updated_at = utc_now()
            self._save_unlocked(doc)
            return rec.to_dict(include_runtime_fields=True)

    def heartbeat(
        self,
        agent_id: str,
        *,
        watcher_pid: int | None = None,
        status: str | None = None,
        run_state: str | None = None,
    ) -> dict[str, Any]:
        aid = str(agent_id or "").strip()
        if status is not None and status not in VALID_AGENT_STATUSES:
            raise ValueError(f"Invalid agent status {status!r}; expected {VALID_AGENT_STATUSES}")
        now = utc_now()
        with self.lock():
            doc = self._load_unlocked()
            rec = next((a for a in doc["agents"] if a.agent_id == aid), None)
            if rec is None:
                raise KeyError(f"Agent not found: {aid}")
            if watcher_pid is not None:
                rec.watcher_pid = _opt_pid(watcher_pid)
            rec.watcher_heartbeat_at = now
            rec.last_seen_at = now
            rec.updated_at = now
            if status is not None:
                rec.status = status
            elif rec.managed and rec.status == "offline":
                rec.status = "online"
            if run_state is not None:
                rec.run_state = str(run_state).strip()
            self._save_unlocked(doc)
            return rec.to_dict(include_runtime_fields=True)

    def delete(self, agent_id: str) -> dict[str, Any]:
        aid = str(agent_id or "").strip()
        with self.lock():
            doc = self._load_unlocked()
            idx = next((i for i, a in enumerate(doc["agents"]) if a.agent_id == aid), None)
            if idx is None:
                raise KeyError(f"Agent not found: {aid}")
            removed = doc["agents"].pop(idx)
            self._save_unlocked(doc)
            return removed.to_dict(include_runtime_fields=True)

    def sync_discovered_agents(self, discovered_items: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """Merge discovered conversations without overwriting managed bindings."""
        now = utc_now()
        created_ids: list[str] = []
        updated_ids: list[str] = []
        with self.lock():
            doc = self._load_unlocked()
            by_conv: dict[str, AgentRecord] = {}
            for a in doc["agents"]:
                if a.conversation_id and (a.conversation_id not in by_conv or a.managed):
                    by_conv[a.conversation_id] = a
            by_id = {a.agent_id: a for a in doc["agents"]}
            for item in discovered_items:
                conv_id = str(item.get("conversation_id") or "").strip()
                raw_aid = str(item.get("agent_id") or "").strip()
                if not conv_id and not raw_aid:
                    continue
                rec = by_conv.get(conv_id) if conv_id else None
                if rec is None and raw_aid:
                    rec = by_id.get(raw_aid)
                disp = str(item.get("display_name") or "").strip()
                run_state = str(item.get("run_state") or "").strip()
                parent_cid = str(item.get("parent_conversation_id") or "").strip()
                proj_id = str(item.get("project_id") or "").strip()
                if rec is not None:
                    if disp:
                        rec.display_name = disp
                    if run_state:
                        rec.run_state = run_state
                    if not rec.parent_conversation_id and parent_cid:
                        rec.parent_conversation_id = parent_cid
                    if not rec.project_id and proj_id:
                        rec.project_id = proj_id
                    if not rec.managed:
                        rec.status = "discovered"
                    rec.last_seen_at = now
                    rec.updated_at = now
                    updated_ids.append(rec.agent_id)
                else:
                    base_id = raw_aid or f"ag-{conv_id[:12]}"
                    aid = base_id
                    suffix = 2
                    while aid in by_id:
                        aid = f"{base_id}-{suffix}"
                        suffix += 1
                    rec = AgentRecord(
                        agent_id=aid,
                        display_name=disp or aid,
                        kind="standalone",
                        runtime=str(item.get("runtime") or "antigravity"),
                        conversation_id=conv_id,
                        parent_conversation_id=parent_cid,
                        project_id=proj_id,
                        managed=False,
                        status="discovered",
                        run_state=run_state,
                        created_at=now,
                        updated_at=now,
                        last_seen_at=now,
                    )
                    doc["agents"].append(rec)
                    by_id[aid] = rec
                    if conv_id:
                        by_conv[conv_id] = rec
                    created_ids.append(aid)
            self._save_unlocked(doc)
            agents_out = [a.to_dict(include_runtime_fields=True) for a in doc["agents"]]
        return {
            "discovered_count": len(created_ids) + len(updated_ids),
            "created": created_ids,
            "updated": updated_ids,
            "agents": agents_out,
        }


@dataclass
class AgentEvent:
    """Single cross-agent collaboration message stored in agent_events.json."""

    event_id: str
    from_agent: str = ""
    to_agent: str = ""
    to_conversation_id: str = ""
    node_id: str = ""
    kind: str = "request"
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    claimed_by: str = ""
    claimed_at: str = ""
    result: str = ""
    done_at: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AgentEvent":
        raw_payload = d.get("payload")
        return cls(
            event_id=str(d["event_id"]),
            from_agent=str(d.get("from_agent") or ""),
            to_agent=str(d.get("to_agent") or ""),
            to_conversation_id=str(d.get("to_conversation_id") or ""),
            node_id=str(d.get("node_id") or ""),
            kind=str(d.get("kind") or "request"),
            message=str(d.get("message") or ""),
            payload=dict(raw_payload) if isinstance(raw_payload, dict) else {},
            status=str(d.get("status") or "pending"),
            claimed_by=str(d.get("claimed_by") or ""),
            claimed_at=str(d.get("claimed_at") or ""),
            result=str(d.get("result") or ""),
            done_at=str(d.get("done_at") or ""),
            created_at=str(d.get("created_at") or utc_now()),
            updated_at=str(d.get("updated_at") or utc_now()),
        )


class AgentEventStore(_LockedJsonFile):
    """Atomic, flock-serialized cross-agent event bus (`<root>/agent_events.json`)."""

    def __init__(self, root: Path | str | TreeStore) -> None:
        self._root = root
        super().__init__(_resolve_data_dir(root), AGENT_EVENTS_FILENAME, AGENT_EVENTS_LOCK_FILENAME, ".aev_")
        self.events_path = self.file_path

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.file_path.exists():
            return {
                "schema_version": AGENT_EVENTS_SCHEMA_VERSION,
                "updated_at": utc_now(),
                "next_seq": 1,
                "events": [],
            }
        raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        items = [AgentEvent.from_dict(x) for x in raw.get("events", [])]
        next_seq = int(raw.get("next_seq") or (len(items) + 1))
        return {
            "schema_version": str(raw.get("schema_version") or AGENT_EVENTS_SCHEMA_VERSION),
            "updated_at": str(raw.get("updated_at") or utc_now()),
            "next_seq": max(next_seq, len(items) + 1),
            "events": items,
        }

    def _save_unlocked(self, doc: dict[str, Any]) -> None:
        self._atomic_write_json(
            {
                "schema_version": AGENT_EVENTS_SCHEMA_VERSION,
                "updated_at": utc_now(),
                "next_seq": int(doc["next_seq"]),
                "events": [e.to_dict() for e in doc["events"]],
            }
        )

    def list(
        self,
        *,
        to_agent: str | None = None,
        from_agent: str | None = None,
        status: str | Iterable[str] | None = None,
        node_id: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        allowed_statuses: set[str] | None = None
        if status is not None:
            if isinstance(status, str):
                parts = [s.strip() for s in status.split(",") if s.strip()]
                allowed_statuses = set(parts) if parts else None
            else:
                allowed_statuses = {str(s).strip() for s in status if str(s).strip()}
        with self.lock():
            doc = self._load_unlocked()
            out: list[dict[str, Any]] = []
            for ev in doc["events"]:
                if to_agent and ev.to_agent != to_agent:
                    continue
                if from_agent and ev.from_agent != from_agent:
                    continue
                if allowed_statuses is not None and ev.status not in allowed_statuses:
                    continue
                if node_id and ev.node_id != node_id:
                    continue
                if kind and ev.kind != kind:
                    continue
                out.append(ev.to_dict())
            return out

    def dispatch(
        self,
        *,
        to_agent: str,
        message: str,
        from_agent: str = "",
        to_conversation_id: str = "",
        node_id: str = "",
        kind: str = "request",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        target = str(to_agent or "").strip()
        if not target:
            raise ValueError("to_agent is required")
        clean_msg = str(message or "").strip()
        if not clean_msg:
            raise ValueError("message is required")
        if kind not in VALID_EVENT_KINDS:
            raise ValueError(f"Invalid event kind {kind!r}; expected {VALID_EVENT_KINDS}")
        conv = str(to_conversation_id or "").strip()
        if not conv:
            ag = AgentStore(self._root).get(target)
            if ag:
                conv = str(ag.get("conversation_id") or "")
        now = utc_now()
        with self.lock():
            doc = self._load_unlocked()
            seq = int(doc["next_seq"])
            ev = AgentEvent(
                event_id=f"EV-{seq:04d}",
                from_agent=str(from_agent or "").strip(),
                to_agent=target,
                to_conversation_id=conv,
                node_id=str(node_id or "").strip(),
                kind=kind,
                message=clean_msg,
                payload=dict(payload) if isinstance(payload, dict) else {},
                status="pending",
                created_at=now,
                updated_at=now,
            )
            doc["events"].append(ev)
            doc["next_seq"] = seq + 1
            self._save_unlocked(doc)
            return ev.to_dict()

    def claim(self, event_id: str, *, claimed_by: str = "") -> dict[str, Any]:
        eid = str(event_id or "").strip()
        with self.lock():
            doc = self._load_unlocked()
            ev = next((e for e in doc["events"] if e.event_id == eid), None)
            if ev is None:
                raise KeyError(f"Agent event not found: {eid}")
            if ev.status != "pending":
                raise ValueError(f"Cannot claim event {eid} in state {ev.status!r}")
            now = utc_now()
            ev.status = "claimed"
            ev.claimed_by = str(claimed_by or ev.to_agent or "agent").strip()
            ev.claimed_at = now
            ev.updated_at = now
            self._save_unlocked(doc)
            return ev.to_dict()

    def done(self, event_id: str, *, status: str = "done", result: str = "") -> dict[str, Any]:
        eid = str(event_id or "").strip()
        if status not in ("done", "failed"):
            raise ValueError(f"Invalid terminal event status {status!r}; expected 'done' or 'failed'")
        with self.lock():
            doc = self._load_unlocked()
            ev = next((e for e in doc["events"] if e.event_id == eid), None)
            if ev is None:
                raise KeyError(f"Agent event not found: {eid}")
            now = utc_now()
            ev.status = status
            ev.result = str(result or "").strip()
            ev.done_at = now
            ev.updated_at = now
            self._save_unlocked(doc)
            return ev.to_dict()


def _doc_prefix_match_len(page: str, prefix: str) -> int:
    """Return matched prefix length on a path-segment boundary, or -1 if unmatched."""
    try:
        norm_pref = normalize_doc_prefix(prefix)
    except PermissionError:
        return -1
    p_clean = norm_pref.rstrip("/")
    if not p_clean:
        return -1
    if page == p_clean or page.startswith(p_clean + "/"):
        return len(p_clean)
    return -1


def _empty_route() -> dict[str, str]:
    return {"agent_id": "", "display_name": "", "conversation_id": "", "matched_by": "none"}


def _default_coordinator_route(managed_agents: list[dict[str, Any]]) -> dict[str, str]:
    for ag in managed_agents:
        if ag.get("is_default_coordinator"):
            return {
                "agent_id": str(ag["agent_id"]),
                "display_name": str(ag.get("display_name") or ag["agent_id"]),
                "conversation_id": str(ag.get("conversation_id") or ""),
                "matched_by": "default_coordinator",
            }
    return _empty_route()


def resolve_doc_route(root: Path | str | TreeStore, page_path: str) -> dict[str, str]:
    """Resolve document path to a managed Agent by longest doc prefix or default coordinator."""
    managed = AgentStore(root).list(managed_only=True)
    if not managed:
        return _empty_route()
    try:
        norm_page = normalize_page_path(page_path)
    except (PermissionError, ValueError):
        norm_page = ""
    candidates: list[tuple[int, bool, str, dict[str, Any], str]] = []
    if norm_page:
        for ag in managed:
            for pref in ag.get("owned_doc_prefixes") or []:
                mlen = _doc_prefix_match_len(norm_page, str(pref))
                if mlen > 0:
                    candidates.append(
                        (-mlen, bool(ag.get("is_default_coordinator")), str(ag["agent_id"]), ag, str(pref))
                    )
    if candidates:
        candidates.sort(key=lambda t: (t[0], t[1], t[2]))
        _, _, _, winner, matched_pref = candidates[0]
        return {
            "agent_id": str(winner["agent_id"]),
            "display_name": str(winner.get("display_name") or winner["agent_id"]),
            "conversation_id": str(winner.get("conversation_id") or ""),
            "matched_by": f"doc_prefix:{matched_pref}",
        }
    return _default_coordinator_route(managed)


def resolve_node_route(
    root: Path | str | TreeStore,
    node_id: str,
    nodes_map: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve a Task-Tree node by walking parent_id upward to owned_nodes or default coordinator."""
    managed = AgentStore(root).list(managed_only=True)
    if not managed:
        return _empty_route()
    if nodes_map is None:
        store = root if isinstance(root, TreeStore) else TreeStore(root)
        try:
            nodes_map = store.load().nodes
        except FileNotFoundError:
            nodes_map = {}

    nid = str(node_id or "").strip()
    cur: str | None = nid if nid else None
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        owners = [ag for ag in managed if cur in (ag.get("owned_nodes") or [])]
        if owners:
            owners.sort(key=lambda a: (bool(a.get("is_default_coordinator")), str(a["agent_id"])))
            winner = owners[0]
            kind = "node" if cur == nid else "ancestor_node"
            return {
                "agent_id": str(winner["agent_id"]),
                "display_name": str(winner.get("display_name") or winner["agent_id"]),
                "conversation_id": str(winner.get("conversation_id") or ""),
                "matched_by": f"{kind}:{cur}",
            }
        node_obj = nodes_map.get(cur) if nodes_map else None
        if node_obj is None:
            break
        parent = node_obj.get("parent_id") if isinstance(node_obj, dict) else getattr(node_obj, "parent_id", None)
        cur = str(parent).strip() if parent else None
    return _default_coordinator_route(managed)


def _antigravity_post(
    method: str,
    payload: dict[str, Any],
    *,
    ls_address: str,
    csrf_token: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    addr = ls_address.strip()
    if not addr.startswith(("http://", "https://")):
        addr = f"http://{addr}"
    url = f"{addr.rstrip('/')}/product.v1.ConversationService/{method}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_conversation_info(conv: dict[str, Any]) -> dict[str, str]:
    cid = str(conv.get("id") or "").strip()
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    st = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    title = str(ann.get("title") or st.get("summary") or cid[:12]).strip()
    return {
        "conversation_id": cid,
        "display_name": title,
        "parent_conversation_id": str(meta.get("parentConversationId") or "").strip(),
        "project_id": str(meta.get("projectId") or "").strip(),
        "run_state": str(st.get("runState") or "").strip(),
        "runtime": "antigravity",
    }


def fetch_antigravity_conversation(
    conversation_id: str,
    *,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    timeout: float = 3.0,
) -> dict[str, str] | None:
    """Best-effort fetch of a single Antigravity conversation's title and metadata."""
    cid = str(conversation_id or "").strip()
    addr = str(ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    tok = str(csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    if not cid or not addr or not tok:
        return None
    try:
        raw = _antigravity_post("GetConversation", {"conversationId": cid}, ls_address=addr, csrf_token=tok, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    conv = raw.get("conversation") if isinstance(raw.get("conversation"), dict) else raw
    if not isinstance(conv, dict) or not conv.get("id"):
        return None
    return _extract_conversation_info(conv)


def discover_antigravity_conversations(
    root: Path | str | TreeStore,
    *,
    project_id: str | None = None,
    all_projects: bool = False,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    page_size: int = 50,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Discover local Antigravity conversations and merge into agents.json safely."""
    addr = str(ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    tok = str(csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    store = AgentStore(root)
    if not addr or not tok:
        return {
            "ok": True,
            "skipped": True,
            "reason": "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN is not set",
            "discovered_count": 0,
            "created": [],
            "updated": [],
            "agents": store.list(),
        }
    eff_project = "" if all_projects else str(
        project_id if project_id is not None else os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
    ).strip()

    items: list[dict[str, str]] = []
    page_token = ""
    for _ in range(5):
        body: dict[str, Any] = {"pageSize": max(1, min(100, int(page_size))), "includeArchived": False}
        if eff_project:
            body["projectId"] = eff_project
        if page_token:
            body["pageToken"] = page_token
        raw = _antigravity_post("ListConversations", body, ls_address=addr, csrf_token=tok, timeout=timeout)
        for conv in raw.get("conversations") or []:
            if isinstance(conv, dict) and conv.get("id"):
                items.append(_extract_conversation_info(conv))
        page_token = str(raw.get("nextPageToken") or "").strip()
        if not page_token:
            break

    sync_res = store.sync_discovered_agents(items)
    return {"ok": True, "skipped": False, **sync_res}
