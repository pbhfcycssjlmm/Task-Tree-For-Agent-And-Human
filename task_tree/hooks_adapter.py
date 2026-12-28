# SPDX-License-Identifier: Apache-2.0
"""Generic Agent Lifecycle Hook adapter (Antigravity hooks.json compatible).

Pure task-management hooks (zero domain/machine coupling):
- SessionStart: injects compact `tt resume` recovery packet (+ optional external provider stdout).
- PreInvocation: debounced turn-start (`invocationNum == 0`) injection whenever
  tree state changed externally, unread Human Inbox notes exist, or an optional
  workspace extension provider signals an alert.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .engine import TaskTreeEngine
from .store import TreeStore


def _state_file(payload: dict[str, Any], store: TreeStore) -> Path:
    art = str(payload.get("artifactDirectoryPath") or "").strip()
    base = Path(art) / "scratch" if art else store.data_dir
    base.mkdir(parents=True, exist_ok=True)
    return base / ".tasktree_hook_state.json"


def _load_state(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        return {}


def _save_state(path: Path, data: dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except Exception:
        pass


def _run_extra_provider(cmd: str) -> str:
    if not cmd.strip():
        return ""
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def emit_session_start(store: TreeStore, payload: dict[str, Any], *, extra_context_cmd: str = "") -> dict[str, Any]:
    if not store.exists():
        return {}
    md = TaskTreeEngine(store).render_resume_markdown()
    extra = _run_extra_provider(extra_context_cmd)
    if extra:
        md = md + "\n\n" + extra
    return {"injectSteps": [{"systemMessage": {"systemMessage": md}}]}


def emit_pre_invocation(store: TreeStore, payload: dict[str, Any], *, extra_context_cmd: str = "") -> dict[str, Any]:
    if not store.exists() or int(payload.get("invocationNum") or 0) != 0:
        return {}
    eng = TaskTreeEngine(store)
    pkt = eng.build_resume_packet()
    unread = pkt.get("unread_human_notes") or []
    extra = _run_extra_provider(extra_context_cmd)
    extra_alert = "OVERDUE" in extra or "ALERT" in extra or "WARNING" in extra
    sig_src = json.dumps({
        "updated_at": pkt.get("updated_at"),
        "unread_ids": [x["note_id"] for x in unread],
        "extra_hash": hashlib.sha1(extra.encode("utf-8")).hexdigest()[:8] if extra else "",
        "steps_bucket": int(payload.get("initialNumSteps") or 0) // 40,
    }, sort_keys=True)
    sig = hashlib.sha1(sig_src.encode("utf-8")).hexdigest()[:12]

    conv_id = str(payload.get("conversationId") or "default")
    sf = _state_file(payload, store)
    state = _load_state(sf)
    prev_sig = state.get(conv_id, {}).get("sig")
    if not (unread or extra_alert or sig != prev_sig):
        return {}
    state[conv_id] = {"sig": sig, "updated_at": pkt.get("updated_at")}
    _save_state(sf, state)
    md = eng.render_resume_markdown()
    if extra:
        md = md + "\n\n" + extra
    return {"injectSteps": [{"systemMessage": {"systemMessage": md}}], "terminationBehavior": ""}


def run_hook_cli(store: TreeStore, event: str, *, extra_context_cmd: str = "") -> int:
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {}
    ev = event or str(payload.get("hookEventName") or "")
    if ev == "SessionStart":
        res = emit_session_start(store, payload, extra_context_cmd=extra_context_cmd)
    elif ev == "PreInvocation":
        res = emit_pre_invocation(store, payload, extra_context_cmd=extra_context_cmd)
    else:
        res = {}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0
