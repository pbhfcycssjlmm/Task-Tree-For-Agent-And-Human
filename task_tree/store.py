# SPDX-License-Identifier: Apache-2.0
"""Git-native atomic JSON store + append-only JSONL event log for task trees."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .models import FocusFrame, HumanNote, SCHEMA_VERSION, TaskNode, VALID_INBOX_ACTIONS, utc_now

DEFAULT_DIRNAME = ".tasktree"
TREE_FILENAME = "tree.json"
EVENTS_FILENAME = "events.jsonl"
LOCK_FILENAME = ".lock"
_POST_SAVE_SKIP_EVENTS = frozenset({"init", "ext_set", "ext_delete"})


def is_pid_alive(pid: int) -> bool:
    """Cross-platform OS PID liveness probe (POSIX kill(0), Windows OpenProcess)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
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


@dataclass
class TreeDoc:
    schema_version: str = SCHEMA_VERSION
    project: str = "Untitled Project"
    description: str = ""
    updated_at: str = field(default_factory=utc_now)
    active_node_id: str | None = None
    focus_stack: list[FocusFrame] = field(default_factory=list)
    nodes: dict[str, TaskNode] = field(default_factory=dict)
    human_inbox: list[HumanNote] = field(default_factory=list)
    extensions: dict[str, Any] = field(default_factory=dict)
    next_seq: int = 1
    next_note_seq: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project": self.project,
            "description": self.description,
            "updated_at": self.updated_at,
            "active_node_id": self.active_node_id,
            "focus_stack": [asdict(f) for f in self.focus_stack],
            "nodes": {nid: self.nodes[nid].to_dict() for nid in sorted(self.nodes)},
            "human_inbox": [asdict(n) for n in self.human_inbox],
            "extensions": self.extensions,
            "next_seq": self.next_seq,
            "next_note_seq": self.next_note_seq,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TreeDoc":
        nodes_raw = d.get("nodes") or {}
        return cls(
            schema_version=str(d.get("schema_version") or SCHEMA_VERSION),
            project=str(d.get("project") or "Untitled Project"),
            description=str(d.get("description") or ""),
            updated_at=str(d.get("updated_at") or utc_now()),
            active_node_id=d.get("active_node_id"),
            focus_stack=[FocusFrame.from_dict(x) for x in d.get("focus_stack", [])],
            nodes={k: TaskNode.from_dict(v) for k, v in nodes_raw.items()},
            human_inbox=[HumanNote.from_dict(x) for x in d.get("human_inbox", [])],
            extensions=dict(d.get("extensions") or {}),
            next_seq=int(d.get("next_seq") or (len(nodes_raw) + 1)),
            next_note_seq=int(d.get("next_note_seq") or (len(d.get("human_inbox", [])) + 1)),
        )


class TreeStore:
    """Atomic, Git-diffable persistence backed by `<root>/.tasktree/tree.json`."""

    def __init__(self, root: Path | str) -> None:
        p = Path(root).resolve()
        if p.name == TREE_FILENAME:
            self.data_dir = p.parent
            self.tree_path = p
        elif p.name == DEFAULT_DIRNAME or (p / TREE_FILENAME).exists():
            self.data_dir = p
            self.tree_path = p / TREE_FILENAME
        else:
            self.data_dir = p / DEFAULT_DIRNAME
            self.tree_path = self.data_dir / TREE_FILENAME
        self.events_path = self.data_dir / EVENTS_FILENAME
        self.lock_path = self.data_dir / LOCK_FILENAME
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._pending_hook_event: dict[str, Any] | None = None

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize concurrent read-modify-write ops across threads & processes."""
        pending: dict[str, Any] | None = None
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
                if self._lock_depth == 0 and self._pending_hook_event is not None:
                    pending = self._pending_hook_event
                    self._pending_hook_event = None
        if pending is not None:
            self._run_post_save_hook(pending)

    def exists(self) -> bool:
        return self.tree_path.exists()

    def init(self, project: str, description: str = "", force: bool = False) -> TreeDoc:
        with self.lock():
            if self.exists() and not force:
                raise FileExistsError(f"Task tree already exists at {self.tree_path}")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            doc = TreeDoc(project=project, description=description)
            self.save(doc, event={"type": "init", "project": project})
            return doc

    def load(self) -> TreeDoc:
        if not self.exists():
            raise FileNotFoundError(
                f"No task tree found at {self.tree_path}. Run `tt init` first."
            )
        raw = json.loads(self.tree_path.read_text(encoding="utf-8"))
        return TreeDoc.from_dict(raw)

    def _run_post_save_hook(self, event: dict[str, Any] | None) -> None:
        cmd = os.environ.get("TASKTREE_POST_SAVE_CMD", "").strip()
        if not cmd or os.environ.get("TASKTREE_IN_POST_SAVE") == "1":
            return
        etype = str((event or {}).get("type") or "")
        if etype in _POST_SAVE_SKIP_EVENTS:
            return
        env = dict(os.environ)
        env["TASKTREE_IN_POST_SAVE"] = "1"
        env["TASKTREE_ROOT"] = str(self.data_dir)
        env["TASKTREE_EVENT_TYPE"] = etype
        try:
            subprocess.run(cmd, shell=True, env=env, capture_output=True, text=True, timeout=3)
        except Exception:
            pass

    def save(self, doc: TreeDoc, event: dict[str, Any] | None = None) -> None:
        with self.lock():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            doc.schema_version = SCHEMA_VERSION
            doc.updated_at = utc_now()
            payload = json.dumps(doc.to_dict(), indent=2, ensure_ascii=False) + "\n"
            fd, tmp = tempfile.mkstemp(prefix=".tree_", suffix=".tmp", dir=str(self.data_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.tree_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            if event is not None:
                rec = {"ts": doc.updated_at, **event}
                with self.events_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if str(event.get("type") or "") not in _POST_SAVE_SKIP_EVENTS:
                    self._pending_hook_event = event

    def recent_events(self, limit: int = 30) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        lines = [l for l in self.events_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        out: list[dict[str, Any]] = []
        for l in lines[-limit:]:
            try:
                out.append(json.loads(l))
            except json.JSONDecodeError:
                continue
        return out


def add_inbox_note(
    root: Path | str | TreeStore,
    node_id: str,
    text: str,
    *,
    author: str = "human",
    action: str = "comment",
    target_agent_id: str = "",
    target_agent_name: str = "",
) -> HumanNote:
    """Append a Human Inbox note with automatic agent routing when target_agent_id is omitted."""
    from .agents import AgentStore, resolve_node_route

    store = root if isinstance(root, TreeStore) else TreeStore(root)
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("Human note text must be non-empty")
    if action not in VALID_INBOX_ACTIONS:
        raise ValueError(f"Invalid inbox action {action!r}; expected {VALID_INBOX_ACTIONS}")
    req_agent_id = str(target_agent_id or "").strip()
    req_agent_name = str(target_agent_name or "").strip()
    with store.lock():
        doc = store.load()
        if node_id and node_id not in doc.nodes:
            raise KeyError(f"Node {node_id!r} not found")
        resolved_agent_id = req_agent_id
        resolved_agent_name = req_agent_name
        if resolved_agent_id:
            if not resolved_agent_name:
                ag = AgentStore(store).get(resolved_agent_id)
                if ag:
                    resolved_agent_name = str(ag.get("display_name") or resolved_agent_id)
        else:
            route = resolve_node_route(store, node_id, doc.nodes)
            if route.get("agent_id"):
                resolved_agent_id = str(route["agent_id"])
                resolved_agent_name = str(route.get("display_name") or resolved_agent_id)
        nid = f"N-{doc.next_note_seq}"
        doc.next_note_seq += 1
        note = HumanNote(
            note_id=nid,
            node_id=node_id,
            author=str(author or "human").strip() or "human",
            text=cleaned,
            action=action,
            target_agent_id=resolved_agent_id,
            target_agent_name=resolved_agent_name,
        )
        doc.human_inbox.append(note)
        evt: dict[str, Any] = {"type": "human_note", "note_id": nid, "node_id": node_id, "action": action}
        if resolved_agent_id:
            evt["target_agent_id"] = resolved_agent_id
        store.save(doc, event=evt)
        return note


def claim_inbox_note_for_agent(
    root: Path | str | TreeStore,
    note_id: str,
    agent_id: str,
) -> HumanNote:
    """Atomically mark an unacked inbox note as claimed for routed delivery to an agent."""
    store = root if isinstance(root, TreeStore) else TreeStore(root)
    nid = str(note_id or "").strip()
    aid = str(agent_id or "").strip()
    if not aid:
        raise ValueError("agent_id must be non-empty")
    with store.lock():
        doc = store.load()
        for note in doc.human_inbox:
            if note.note_id == nid:
                if note.acked:
                    raise ValueError(f"Human note {nid!r} is already acknowledged")
                if note.routed_claimed_by:
                    raise ValueError(
                        f"Human note {nid!r} is already claimed by {note.routed_claimed_by!r}"
                    )
                note.routed_claimed_by = aid
                note.routed_claimed_at = utc_now()
                store.save(
                    doc,
                    event={"type": "human_note_routed_claim", "note_id": nid, "agent_id": aid},
                )
                return note
        raise KeyError(f"Human note {nid!r} not found")
