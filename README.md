# Task-Tree-For-Agent-And-Human

> **A zero-dependency, Git-native hierarchical task tree with a Focus/Interrupt Preemption Stack, compaction-proof lineage resume, `beads` interoperability, and a live Human Web UI + async Human Inbox.**
>
> **面向 AI Agent 与人类协同的轻量级任务管理树：支持临时插队抢占与快照弹回、抗上下文压缩极简恢复、人类零打扰实时可视化看板与异步批注。**

---

## Why This Exists (Incremental Value, Zero Wheel-Reinvention)

Great open-source tools already exist for agent task tracking—we intentionally **do not duplicate them** and instead build strictly on the 4 incremental gaps left open when humans and AI agents co-run long-horizon, multi-track projects:

| Prior Art | What It Already Solves Well | What Remains Missing (Our Incremental Focus) |
|---|---|---|
| [`steveyegge/beads`](https://github.com/steveyegge/beads) (MIT) | Git-backed `.beads/issues.jsonl` + dependency graph + `bd ready` queue | Flat CLI issue list; no **Focus/Interrupt Preemption Stack** or **live Human Tree UI** |
| [`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban) (Apache-2.0) | Visual Kanban board for parallel coding agents (Git worktrees) | Flat Kanban columns rather than deep task trees + compaction-proof resume stack |
| [`eyaltoledano/claude-task-master`](https://github.com/eyaltoledano/claude-task-master) | PRD -> Task/Subtask decomposition | Static initial plan; weak on frequent mid-flight interrupts & async job handles |
| [`krlohnes/task-tree-mcp`](https://github.com/krlohnes/task-tree-mcp) (MIT) | Lineage Injection & Completion Criteria | Binary SQLite (not Git-diffable); no standalone live Human Web UI or preemption stack |

### Our 4 Incremental Additions
1. **Explicit Focus / Interrupt Preemption Stack (`tt push` / `tt pop`)**: When a human interrupts with an urgent task or topic switch, `tt push` automatically marks the current task `preempted`, saves a structured `checkpoint` (progress + exact next step), and focuses the urgent node. When done, `tt pop` restores the exact interrupted branch.
2. **Compaction-Proof Bounded Resume (`tt resume`)**: Pure-text Git-diffable `.tasktree/tree.json` + append-only `.tasktree/events.jsonl`. After context compaction or a fresh session, one call returns `< 600 tokens` covering: **Unread Human Inbox -> Active Lineage -> Suspended Focus Stack -> Running Async Handles -> Top Ready Leaves**.
3. **Zero-Deploy Human Live Tree UI + Async Human Inbox (`tt serve` & `tt export-html`)**: Humans can monitor the full live tree, preemption stack, running external jobs (experiments/PRs/crons), and evidence drawers without interrupting the agent—and leave async annotations/reprioritizations in **Human Inbox** for the agent to consume next turn.
4. **Open Interop & Zero Dependencies**: Pure Python 3.9+ stdlib (zero pip dependencies), bidirectional **`beads` `.beads/issues.jsonl` import/export**, stdio **MCP Server (`tt mcp`)**, and drop-in **Agent Skill (`skills/task-tree/SKILL.md`)**.

---

## Quickstart (30 Seconds)

```bash
# Run directly with Python 3.9+ (or `pip install -e .` to get `tt`)
python3 -m task_tree init --project "My AI Campaign"
python3 -m task_tree add "Primary Track: Model Optimization" --priority P0
python3 -m task_tree add "Run Full Accuracy Gate" --parent T-1 --priority P0 --criteria "0 errors" --criteria "within 2-sigma"
python3 -m task_tree push T-2 --reason "start primary run"

# Mid-flight urgent interrupt!
python3 -m task_tree add "Urgent Hotfix: Fix CI Guard" --parent T-1 --priority P0
python3 -m task_tree push T-3 --reason "urgent user interrupt" \
  --checkpoint "Dataset staged; ready to launch accuracy run" \
  --next "Launch accuracy run on idle node"

# Context compacted? Recover everything in <600 tokens:
python3 -m task_tree resume

# Finish urgent task with verifiable evidence and pop back to T-2:
python3 -m task_tree done T-3 --evidence "331/331 UTs passing" --ref "commit:a968e35"
python3 -m task_tree pop

# Human Live Web UI (2s auto-refresh + writable Human Inbox):
python3 -m task_tree serve --port 8787
# Or export a single self-contained offline/GitHub-Pages HTML snapshot:
python3 -m task_tree export-html -o tasktree_snapshot.html
```

## Interop (`beads` & MCP)

```bash
# Bidirectional sync with steveyegge/beads
# Generic Parallel Ready-Task Query (zero machine coupling; respects depends_on & exclusive:<group> tags)
python3 -m task_tree ready --limit 3 --tag gpu --json

# Generic Structured Checklist Gate (powers release/PR/self-audit gates via external plugins)
python3 -m task_tree add "Milestone Review" --priority P0 --check-item "c1=Goal alignment" --check-item "c2=Data fairness"
python3 -m task_tree check T-5 c1 --status pass --note "Verified against spec"
python3 -m task_tree check T-5 c2 --status pass --note "Single-var A/B clean"
python3 -m task_tree done T-5 --evidence "All checklist items verified"

# Generic Extension Panel & Agent Lifecycle Hook Adapter (plug in your own private scripts)
python3 -m task_tree ext my_panel --json '{"title":"External Status","status":"ok","banner":"All green"}'
python3 -m task_tree --root /path/to/workspace hook-emit --event SessionStart --extra-context-cmd "./my_private_plugin.py"

# Bidirectional steveyegge/beads Interop
python3 -m task_tree beads-import .beads/issues.jsonl
python3 -m task_tree beads-export .beads/issues.jsonl

# Stdio MCP Server for Antigravity / Claude Code / Cursor
python3 -m task_tree --root /path/to/workspace mcp
```

## License & Attribution

Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for full open-source prior-art attribution.
