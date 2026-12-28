# SPDX-License-Identifier: Apache-2.0
"""Native Agent Lifecycle Hook adapter (Antigravity hooks.json compatible).

Supports:
- SessionStart: unconditionally injects compact `tt resume` recovery packet.
- PreInvocation: debounced turn-start (`invocationNum == 0`) injection whenever
  tree state changed externally, unread Human Inbox notes exist, Self-Audit is
  overdue, or conversation compaction is detected.
- PreToolUse: hard-denies shell commands targeting resources marked `excluded`
  in `.tasktree/tree.json` (e.g., colleague-owned GPU/NPU nodes).
"""
from __future__ import annotations

import hashlib
import json
import re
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


def emit_session_start(store: TreeStore, payload: dict[str, Any]) -> dict[str, Any]:
    if not store.exists():
        return {}
    eng = TaskTreeEngine(store)
    md = eng.render_resume_markdown()
    return {"injectSteps": [{"systemMessage": {"systemMessage": md}}]}


def emit_pre_invocation(store: TreeStore, payload: dict[str, Any]) -> dict[str, Any]:
    if not store.exists():
        return {}
    if int(payload.get("invocationNum") or 0) != 0:
        return {}
    eng = TaskTreeEngine(store)
    pkt = eng.build_resume_packet()
    audit = pkt.get("audit") or {}
    unread = pkt.get("unread_human_notes") or []
    sig_src = json.dumps({
        "updated_at": pkt.get("updated_at"),
        "unread_ids": [x["note_id"] for x in unread],
        "audit_overdue": bool(audit.get("overdue")),
        "steps_bucket": int(payload.get("initialNumSteps") or 0) // 40,
    }, sort_keys=True)
    sig = hashlib.sha1(sig_src.encode("utf-8")).hexdigest()[:12]

    conv_id = str(payload.get("conversationId") or "default")
    sf = _state_file(payload, store)
    state = _load_state(sf)
    prev_sig = state.get(conv_id, {}).get("sig")

    # Always alert when Human Inbox has unread items or Self-Audit is overdue,
    # otherwise inject only when tree state changed or a periodic step bucket ticked.
    must_inject = bool(unread) or bool(audit.get("overdue")) or (sig != prev_sig)
    if not must_inject:
        return {}
    state[conv_id] = {"sig": sig, "updated_at": pkt.get("updated_at")}
    _save_state(sf, state)
    md = eng.render_resume_markdown()
    return {"injectSteps": [{"systemMessage": {"systemMessage": md}}], "terminationBehavior": ""}


def emit_pre_tool_use(store: TreeStore, payload: dict[str, Any]) -> dict[str, Any]:
    if not store.exists():
        return {"decision": "allow"}
    tc = payload.get("toolCall") or {}
    if str(tc.get("name") or "") != "run_command":
        return {"decision": "allow"}
    cmd = str((tc.get("args") or {}).get("CommandLine") or "")
    if not cmd:
        return {"decision": "allow"}
    doc = store.load()
    for slot in doc.resources.values():
        if slot.status != "excluded":
            continue
        # Match explicit resource token or numeric port suffix (e.g. a5-60015 -> -p 60015 / -P 60015)
        tokens = [slot.resource_id]
        m = re.search(r"(\d{4,5})$", slot.resource_id)
        if m:
            port = m.group(1)
            if re.search(rf"(-[pP]\s*{port}\b|:{port}\b)", cmd):
                return {
                    "decision": "deny",
                    "reason": f"Blocked by Task-Tree resource guard: {slot.resource_id} is EXCLUDED ({slot.note or 'protected'}). Never touch excluded nodes.",
                }
        for tok in tokens:
            if tok and re.search(rf"\b{re.escape(tok)}\b", cmd) and "task_tree" not in cmd:
                return {
                    "decision": "deny",
                    "reason": f"Blocked by Task-Tree resource guard: {slot.resource_id} is EXCLUDED ({slot.note or 'protected'}).",
                }
    return {"decision": "allow"}


def run_hook_cli(store: TreeStore, event: str) -> int:
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {}
    ev = event or str(payload.get("hookEventName") or "")
    if ev == "SessionStart":
        res = emit_session_start(store, payload)
    elif ev == "PreInvocation":
        res = emit_pre_invocation(store, payload)
    elif ev == "PreToolUse":
        res = emit_pre_tool_use(store, payload)
    else:
        res = {}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0
