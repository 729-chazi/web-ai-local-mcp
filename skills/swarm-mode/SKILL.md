---
name: swarm-mode
description: Zero-external-CLI Swarm workflow for complex multi-module coding tasks using Coordinator planning, parallel Subagent workers, shared swarm_board coordination, atomic batch_edit_files, isolated Git worktree_manage, and independent @verifier review.
---

# Swarm Mode Workflow

Use this workflow when a task spans multiple independent modules, files, or layers (for example: backend + frontend + tests, or parallel refactoring across subsystems). Do **not** use Swarm overhead for small single-file fixes.

## Roles

1. **Coordinator (Main Session)**:
   - Calls `inspect_project` and `batch_read_files` to understand the codebase first.
   - Decomposes the goal into 2–5 disjoint tasks with explicit **owned files** and **forbidden files** so workers never collide.
   - Initializes the shared board via `swarm_board(action="init", goal="...", tasks=[...])`.
   - Applies local file changes using `batch_edit_files` (all-or-nothing atomic multi-file edits) or isolates risky experiments in Git worktrees via `worktree_manage`.
   - Runs tests and gates completion through `@verifier`.
2. **Parallel Workers (Subagents)**:
   - Each worker receives a self-contained brief (exact file excerpts, interface contracts, owned files, acceptance criteria) and runs in parallel without external CLI dependencies.
   - Workers produce exact, reviewable patch plans, code implementations, or deep analyses without stepping outside their assigned scope.
3. **Adversarial `@verifier` (Independent Subagent)**:
   - Spawned after implementation and automated tests pass.
   - Reviews the complete diff and test output for security, concurrency, edge cases, and regressions, returning either concrete High/Medium findings or `PASS`.

## Step-by-Step Execution

1. **Orient Once**: Call `inspect_project(path)` and `batch_read_files` / `batch_search_files` to gather full context in 1–2 turns.
2. **Initialize Board**: Call `swarm_board(action="init", goal="...", tasks=[{"id": "T1", "title": "...", "owner": "worker-api", "files": ["..."]}, ...])`.
3. **Optional Branch Isolation**: If the change is experimental or touches sensitive shared code, call `worktree_manage(action="create", repo_path="...", name="<task-slug>")` so edits stay isolated on `swarm/<task-slug>`.
4. **Dispatch Parallel Workers**: Spawn parallel subagents for independent tasks (e.g., design/implementation drafts for disjoint modules), updating `swarm_board(action="update_task", ...)` and `swarm_board(action="post", ...)` at milestones so progress is visible live in `/activity`.
5. **Apply Atomically**: Use `batch_edit_files` to apply coordinated edits across up to 8 files atomically with per-file rollback snapshots.
6. **Verify & Review**: Run automated tests (`run_command` or `start_background_command`), then dispatch an independent `@verifier` subagent with the complete diff and test output. Fix any High/Medium issues and re-verify until `PASS`.
7. **Merge & Clean Up**: If a worktree was used, inspect via `worktree_manage(action="diff", ...)`, merge via `worktree_manage(action="merge", ...)`, and clean up via `worktree_manage(action="remove", ...)`. Mark all tasks `done` on `swarm_board`.
