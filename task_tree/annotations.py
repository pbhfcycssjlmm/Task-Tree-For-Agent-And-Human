# SPDX-License-Identifier: Apache-2.0
"""Cross-process locked annotation store and document version fingerprinting."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .models import utc_now
from .store import DEFAULT_DIRNAME, TREE_FILENAME, TreeStore

ANNOTATIONS_SCHEMA_VERSION = "1.0.0"
ANNOTATIONS_FILENAME = "annotations.json"
ANNOTATIONS_LOCK_FILENAME = ".annotations.lock"
VALID_ANNOTATION_STATUSES = ("pending", "claimed", "applied", "resolved")
MAX_CONTEXT_CHARS = 120


def normalize_page_path(path: str) -> str:
    """Normalize a relative document path to clean POSIX form, rejecting traversal."""
    raw = str(path or "").strip().replace("\\", "/")
    if "\x00" in raw:
        raise ValueError("Invalid null byte in page_path")
    # Strip leading slashes for canonical relative form
    rel = raw.lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise PermissionError(f"Path traversal rejected: {path!r}")
    return "/".join(parts)


def resolve_doc_path(docs_dir: Path | str, rel_path: str) -> Path:
    """Safely resolve `rel_path` inside `docs_dir`, raising PermissionError on escape."""
    docs_root = Path(docs_dir).resolve()
    norm = normalize_page_path(rel_path)
    target = (docs_root / norm).resolve() if norm else docs_root
    try:
        target.relative_to(docs_root)
    except ValueError as exc:
        raise PermissionError(f"Path escapes docs_dir: {rel_path!r}") from exc
    return target


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 of a file without modifying it."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Annotation:
    """Single inline or page-level review annotation left on a served document."""

    annotation_id: str
    page_path: str
    selected_text: str = ""
    context_before: str = ""
    context_after: str = ""
    heading_anchor: str = ""
    comment: str = ""
    author: str = "human"
    target_node_id: str = ""
    target_conversation_id: str = ""
    target_agent_id: str = ""
    target_agent_name: str = ""
    status: str = "pending"
    claimed_by: str = ""
    claimed_at: str = ""
    applied_summary: str = ""
    applied_by: str = ""
    applied_at: str = ""
    file_sha_at_apply: str = ""
    resolved_at: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Annotation":
        return cls(
            annotation_id=str(d["annotation_id"]),
            page_path=str(d.get("page_path", "")),
            selected_text=str(d.get("selected_text", "")),
            context_before=str(d.get("context_before", ""))[-MAX_CONTEXT_CHARS:],
            context_after=str(d.get("context_after", ""))[:MAX_CONTEXT_CHARS],
            heading_anchor=str(d.get("heading_anchor", "")),
            comment=str(d.get("comment", "")),
            author=str(d.get("author") or "human"),
            target_node_id=str(d.get("target_node_id", "")),
            target_conversation_id=str(d.get("target_conversation_id", "")),
            target_agent_id=str(d.get("target_agent_id", "")),
            target_agent_name=str(d.get("target_agent_name", "")),
            status=str(d.get("status") or "pending"),
            claimed_by=str(d.get("claimed_by", "")),
            claimed_at=str(d.get("claimed_at", "")),
            applied_summary=str(d.get("applied_summary", "")),
            applied_by=str(d.get("applied_by", "")),
            applied_at=str(d.get("applied_at", "")),
            file_sha_at_apply=str(d.get("file_sha_at_apply", "")),
            resolved_at=str(d.get("resolved_at", "")),
            created_at=str(d.get("created_at") or utc_now()),
            updated_at=str(d.get("updated_at") or utc_now()),
        )


def _resolve_data_dir(root: Path | str | TreeStore) -> Path:
    if isinstance(root, TreeStore):
        return root.data_dir
    p = Path(root).resolve()
    if p.name in (TREE_FILENAME, ANNOTATIONS_FILENAME):
        return p.parent
    if (
        p.name == DEFAULT_DIRNAME
        or (p / TREE_FILENAME).exists()
        or (p / ANNOTATIONS_FILENAME).exists()
    ):
        return p
    return p / DEFAULT_DIRNAME


class AnnotationStore:
    """Atomic, flock-serialized persistence for `<root>/annotations.json`."""

    def __init__(self, root: Path | str | TreeStore) -> None:
        self.data_dir = _resolve_data_dir(root)
        self.annotations_path = self.data_dir / ANNOTATIONS_FILENAME
        self.lock_path = self.data_dir / ANNOTATIONS_LOCK_FILENAME
        self._thread_lock = threading.RLock()
        self._lock_depth = 0

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize concurrent read-modify-write ops across threads & processes."""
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

    def _load_doc_unlocked(self) -> dict[str, Any]:
        if not self.annotations_path.exists():
            return {
                "schema_version": ANNOTATIONS_SCHEMA_VERSION,
                "updated_at": utc_now(),
                "next_seq": 1,
                "annotations": [],
            }
        raw = json.loads(self.annotations_path.read_text(encoding="utf-8"))
        items = [Annotation.from_dict(x) for x in raw.get("annotations", [])]
        next_seq = int(raw.get("next_seq") or (len(items) + 1))
        return {
            "schema_version": str(raw.get("schema_version") or ANNOTATIONS_SCHEMA_VERSION),
            "updated_at": str(raw.get("updated_at") or utc_now()),
            "next_seq": max(next_seq, len(items) + 1),
            "annotations": items,
        }

    def _save_doc_unlocked(self, doc: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        out = {
            "schema_version": ANNOTATIONS_SCHEMA_VERSION,
            "updated_at": utc_now(),
            "next_seq": int(doc["next_seq"]),
            "annotations": [a.to_dict() for a in doc["annotations"]],
        }
        payload = json.dumps(out, indent=2, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=".ann_", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.annotations_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def list(
        self,
        *,
        page_path: str | None = None,
        status: str | Iterable[str] | None = None,
        target_node_id: str | None = None,
        target_conversation_id: str | None = None,
        target_agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_page = normalize_page_path(page_path) if page_path is not None and page_path != "" else None
        allowed_statuses: set[str] | None = None
        if status is not None:
            if isinstance(status, str):
                parts = [s.strip() for s in status.split(",") if s.strip()]
                allowed_statuses = set(parts) if parts else None
            else:
                allowed_statuses = {str(s).strip() for s in status if str(s).strip()}
        with self.lock():
            doc = self._load_doc_unlocked()
            out: list[dict[str, Any]] = []
            for ann in doc["annotations"]:
                if norm_page is not None and ann.page_path != norm_page:
                    continue
                if allowed_statuses is not None and ann.status not in allowed_statuses:
                    continue
                if target_node_id and ann.target_node_id != target_node_id:
                    continue
                if target_conversation_id and ann.target_conversation_id != target_conversation_id:
                    continue
                if target_agent_id and ann.target_agent_id != target_agent_id:
                    continue
                out.append(ann.to_dict())
            return out

    def create(
        self,
        *,
        page_path: str,
        comment: str,
        selected_text: str = "",
        context_before: str = "",
        context_after: str = "",
        heading_anchor: str = "",
        author: str = "human",
        target_node_id: str = "",
        target_conversation_id: str = "",
        target_agent_id: str = "",
        target_agent_name: str = "",
    ) -> dict[str, Any]:
        norm_page = normalize_page_path(page_path)
        if not norm_page:
            raise ValueError("page_path is required")
        clean_comment = str(comment or "").strip()
        if not clean_comment:
            raise ValueError("comment is required")
        now = utc_now()
        with self.lock():
            doc = self._load_doc_unlocked()
            seq = int(doc["next_seq"])
            ann = Annotation(
                annotation_id=f"ANN-{seq:04d}",
                page_path=norm_page,
                selected_text=str(selected_text or "").strip(),
                context_before=str(context_before or "")[-MAX_CONTEXT_CHARS:],
                context_after=str(context_after or "")[:MAX_CONTEXT_CHARS],
                heading_anchor=str(heading_anchor or "").strip(),
                comment=clean_comment,
                author=str(author or "human").strip() or "human",
                target_node_id=str(target_node_id or "").strip(),
                target_conversation_id=str(target_conversation_id or "").strip(),
                target_agent_id=str(target_agent_id or "").strip(),
                target_agent_name=str(target_agent_name or "").strip(),
                status="pending",
                created_at=now,
                updated_at=now,
            )
            doc["annotations"].append(ann)
            doc["next_seq"] = seq + 1
            self._save_doc_unlocked(doc)
            return ann.to_dict()

    def claim(self, annotation_id: str, *, claimed_by: str = "agent") -> dict[str, Any]:
        aid = str(annotation_id or "").strip()
        claimer = str(claimed_by or "agent").strip() or "agent"
        with self.lock():
            doc = self._load_doc_unlocked()
            ann = next((a for a in doc["annotations"] if a.annotation_id == aid), None)
            if ann is None:
                raise KeyError(f"Annotation not found: {aid}")
            if ann.status in ("applied", "resolved"):
                raise ValueError(f"Cannot claim annotation {aid} in terminal/applied state '{ann.status}'")
            now = utc_now()
            ann.status = "claimed"
            ann.claimed_by = claimer
            ann.claimed_at = now
            ann.updated_at = now
            self._save_doc_unlocked(doc)
            return ann.to_dict()

    def apply(
        self,
        annotation_id: str,
        *,
        summary: str = "",
        applied_by: str = "",
        file_sha: str = "",
        docs_dir: Path | str | None = None,
        extra_docs_dirs: dict[str, Path] | None = None,
    ) -> dict[str, Any]:
        aid = str(annotation_id or "").strip()
        with self.lock():
            doc = self._load_doc_unlocked()
            ann = next((a for a in doc["annotations"] if a.annotation_id == aid), None)
            if ann is None:
                raise KeyError(f"Annotation not found: {aid}")
            if ann.status == "resolved":
                raise ValueError(f"Cannot apply already resolved annotation {aid}")
            resolved_sha = str(file_sha or "").strip()
            if not resolved_sha and ann.page_path and (docs_dir is not None or extra_docs_dirs):
                try:
                    target = _resolve_with_mounts(docs_dir, extra_docs_dirs, ann.page_path)
                    if target is not None and target.is_file():
                        resolved_sha = compute_file_sha256(target)
                except (PermissionError, KeyError):
                    resolved_sha = ""
            now = utc_now()
            ann.status = "applied"
            ann.applied_summary = str(summary or "").strip()
            if str(applied_by or "").strip():
                ann.applied_by = str(applied_by).strip()
            elif not ann.applied_by and ann.claimed_by:
                ann.applied_by = ann.claimed_by
            ann.applied_at = now
            ann.file_sha_at_apply = resolved_sha
            ann.updated_at = now
            self._save_doc_unlocked(doc)
            return ann.to_dict()

    def resolve(self, annotation_id: str) -> dict[str, Any]:
        aid = str(annotation_id or "").strip()
        with self.lock():
            doc = self._load_doc_unlocked()
            ann = next((a for a in doc["annotations"] if a.annotation_id == aid), None)
            if ann is None:
                raise KeyError(f"Annotation not found: {aid}")
            now = utc_now()
            ann.status = "resolved"
            ann.resolved_at = now
            ann.updated_at = now
            self._save_doc_unlocked(doc)
            return ann.to_dict()


def list_annotations(
    root: Path | str | TreeStore,
    *,
    page_path: str | None = None,
    status: str | Iterable[str] | None = None,
    target_node_id: str | None = None,
    target_conversation_id: str | None = None,
    target_agent_id: str | None = None,
) -> list[dict[str, Any]]:
    return AnnotationStore(root).list(
        page_path=page_path,
        status=status,
        target_node_id=target_node_id,
        target_conversation_id=target_conversation_id,
        target_agent_id=target_agent_id,
    )


def create_annotation(
    root: Path | str | TreeStore,
    *,
    page_path: str,
    comment: str,
    selected_text: str = "",
    context_before: str = "",
    context_after: str = "",
    heading_anchor: str = "",
    author: str = "human",
    target_node_id: str = "",
    target_conversation_id: str = "",
    target_agent_id: str = "",
    target_agent_name: str = "",
) -> dict[str, Any]:
    return AnnotationStore(root).create(
        page_path=page_path,
        comment=comment,
        selected_text=selected_text,
        context_before=context_before,
        context_after=context_after,
        heading_anchor=heading_anchor,
        author=author,
        target_node_id=target_node_id,
        target_conversation_id=target_conversation_id,
        target_agent_id=target_agent_id,
        target_agent_name=target_agent_name,
    )


def claim_annotation(
    root: Path | str | TreeStore,
    annotation_id: str,
    *,
    claimed_by: str = "agent",
) -> dict[str, Any]:
    return AnnotationStore(root).claim(annotation_id, claimed_by=claimed_by)


def apply_annotation(
    root: Path | str | TreeStore,
    annotation_id: str,
    *,
    summary: str = "",
    applied_by: str = "",
    file_sha: str = "",
    docs_dir: Path | str | None = None,
    extra_docs_dirs: dict[str, Path] | None = None,
) -> dict[str, Any]:
    return AnnotationStore(root).apply(
        annotation_id,
        summary=summary,
        applied_by=applied_by,
        file_sha=file_sha,
        docs_dir=docs_dir,
        extra_docs_dirs=extra_docs_dirs,
    )


def resolve_annotation(root: Path | str | TreeStore, annotation_id: str) -> dict[str, Any]:
    return AnnotationStore(root).resolve(annotation_id)


def _resolve_with_mounts(
    docs_dir: Path | str | None,
    extra_docs_dirs: dict[str, Path] | None,
    rel_path: str,
) -> Path | None:
    norm = normalize_page_path(rel_path)
    if not norm:
        return None
    if norm == "_mount" or norm.startswith("_mount/"):
        parts = norm.split("/")
        if len(parts) < 2 or not extra_docs_dirs or parts[1] not in extra_docs_dirs:
            return None
        return resolve_doc_path(extra_docs_dirs[parts[1]], "/".join(parts[2:]))
    if docs_dir is None:
        return None
    return resolve_doc_path(docs_dir, norm)


def compute_doc_version(
    docs_dir: Path | str | None,
    rel_path: str,
    root: Path | str | TreeStore,
    *,
    extra_docs_dirs: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Compute disk fingerprint + annotation state summary for a served document."""
    norm = normalize_page_path(rel_path)
    exists = False
    mtime: float | None = None
    sha256 = ""
    if norm and (docs_dir is not None or extra_docs_dirs):
        target = _resolve_with_mounts(docs_dir, extra_docs_dirs, norm)
        if target is not None and target.is_file():
            exists = True
            mtime = target.stat().st_mtime
            sha256 = compute_file_sha256(target)

    anns = list_annotations(root, page_path=norm) if norm else []
    counts = {st: 0 for st in VALID_ANNOTATION_STATUSES}
    active_claims: list[dict[str, Any]] = []
    applied_items: list[dict[str, Any]] = []
    for a in anns:
        st = a.get("status", "pending")
        if st in counts:
            counts[st] += 1
        if st == "claimed":
            active_claims.append(
                {
                    "annotation_id": a["annotation_id"],
                    "claimed_by": a.get("claimed_by", ""),
                    "claimed_at": a.get("claimed_at", ""),
                    "heading_anchor": a.get("heading_anchor", ""),
                    "comment": a.get("comment", ""),
                }
            )
        elif st == "applied":
            applied_items.append(a)
    counts["total"] = len(anns)
    latest_applied: dict[str, Any] | None = None
    if applied_items:
        latest = max(applied_items, key=lambda x: str(x.get("applied_at") or x.get("updated_at") or ""))
        latest_applied = {
            "annotation_id": latest["annotation_id"],
            "applied_summary": latest.get("applied_summary", ""),
            "applied_by": latest.get("applied_by", ""),
            "applied_at": latest.get("applied_at", ""),
            "file_sha_at_apply": latest.get("file_sha_at_apply", ""),
        }

    ann_blob = json.dumps(anns, sort_keys=True, ensure_ascii=False).encode("utf-8")
    annotations_hash = hashlib.sha256(ann_blob).hexdigest()[:16]
    return {
        "path": norm,
        "exists": exists,
        "mtime": mtime,
        "sha256": sha256,
        "annotations_hash": annotations_hash,
        "counts": counts,
        "active_claims": active_claims,
        "latest_applied": latest_applied,
    }
