---
name: load
description: Load a task's saved work-state from Outline, when resuming multi-step work or when the user asks for it.
---

Run the worklog-persist skill's **load** step.

1. Confirm the `outline` MCP server is available (`list_collections`). If not, say persistence is unavailable and stop.
2. Run `bash ${CLAUDE_PLUGIN_ROOT}/scripts/resolve-context.sh [slug]` for `world`, `project`, `kb_path`, `tasks_path`, `record_path`. If `ignored`, stop. If `world` is `UNRESOLVED`, stop and suggest `/setup` separately; do not run it during a load.
3. Read the project `INDEX` and its `Key Findings` page if present, even when the new task has no record yet. Apply the skill's scope and status checks. Report relevant findings with their evidence; never create a page, fix a link or mark a stale finding during load.
4. Find the task record among the direct children of `tasks_path` (ask the user for the slug if unclear), then `fetch` it and linked Specs/Plans. If the collection, folder or record is missing, name it; do not create it here.
5. Return a concise current-state summary: objective, status, verified facts, decisions, blockers, next action. Do not restate the whole document.

Read-only. Do not write.
