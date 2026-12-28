---
name: task-tree
description: Maintain a persistent Git-native Task-Tree with Focus/Interrupt Preemption Stack, compaction-proof resume, and Human Inbox coordination across long multi-track sessions.
---

# Task-Tree Protocol (For Agent & Human)

Use this skill whenever a project spans multiple parallel tracks, background jobs, frequent topic switches, or long sessions vulnerable to context compaction.

## 1. On Session Start or After Context Compaction (Mandatory First Step)
Run `tt resume` (or MCP tool `tt_resume`) before acting:
- Check **Unread Human Inbox** first; act on human reprioritizations/redirects and acknowledge via `tt inbox --ack <N-id>`.
- Re-anchor on **Active Focus Lineage** and **Suspended Focus Stack**.
- Inspect **Running Async Handles** (remote jobs, PRs, crons) instead of re-launching duplicates.

## 2. On Topic Switch or Urgent Interrupt (`push` -> work -> `done` -> `pop`)
Never drop the current thread silently when an urgent request arrives:
1. Create the urgent node: `tt add "<urgent title>" --parent <parent_id> --priority P0`
2. Preempt cleanly with a checkpoint snapshot:
   `tt push <urgent_id> --reason "<why>" --checkpoint "<current progress>" --next "<exact next step on resume>"`
3. When finished, close with verifiable evidence:
   `tt done <urgent_id> --evidence "<measured proof>" --ref "<commit/PR/log>"`
4. Restore the exact interrupted branch:
   `tt pop`

## 3. Anti-Confound / Forensic Bisect Foolproofing
Whenever an experiment or change causes an unexpected regression (`> 3%` drop) while `>= 2` variables changed:
- Do **NOT** mark the branch `done` or record a negative conclusion.
- Immediately add a `P0` child node `[FORENSIC_BISECT] Isolate regression on <node>` with acceptance criteria:
  - `List all changed variables via manifest diff`
  - `Read underlying kernel/code path line-by-line`
  - `Verify single-variable A/B (diff_count == 1) before concluding`
- Push focus to the bisect node, resolve the true root cause, attach evidence, then `tt pop`.

## 4. Parallel Multi-Machine Dispatch & Resource Exclusion Guards
- Register execution slots via `tt resource set <id> --group <pool> --status idle|excluded|maintenance`.
- Always bind running remote jobs to their slot via `tt handle <node_id> --handle-id <id> --label "..." --resource <slot>` so `Task-Tree` **hard-blocks** accidental double-booking or touching `excluded` colleague machines.
- When `>= 2` machines in a pool are idle, run `tt dispatch --group <pool>` to pair independent ready leaf tasks 1-to-1 across available slots and launch them in parallel.

## 5. Mechanical Periodic Self-Audit Gate
- Configure recurring audit cadence & checklist dimensions once via `tt audit configure --every-n-done N --every-hours H --dim "..."`.
- Whenever `tt resume` (or an automatic `PreInvocation` hook) raises `⚠️ SELF-AUDIT OVERDUE`, immediately run `tt audit spawn`, verify every dimension empirically, and close via `tt audit complete <node_id> --checks-json <file> --report <path>` (hard-blocks if any dimension is missing or lacks evidence), then `tt pop`.

## 6. Keep Human Visibility Zero-Friction
- After major milestones, run `tt export-html -o <snapshot.html>` or keep `tt serve --port 8787` running so the human can inspect live progress, parallel slots, audit trail, and leave async notes without interrupting the agent.
