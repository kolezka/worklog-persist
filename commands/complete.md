---
name: complete
description: Record the real completion result of a work item in Outline.
---

Run the worklog-persist skill's **complete** step and proactive checkpoint protocol. If a target is missing, run start, never skip the write. Compact an oversized record as in the skill's "Compacting an oversized record". The record's line in the `Tasks` parent body carries the status flag. Each child includes `Record: [<slug>](<record url>)`. Resolve and watch the existing record, then stage a redacted final child with verification commands and decoded outcomes, relevant links, closed items and a record backlink. Include all changed sections except Checkpoints, including Status `complete` and Next action `None`.

**Do not mark complete merely because files changed.** Only claim completion for acceptance criteria actually verified; list unchecked criteria. Reconcile ordered pending entries, listing all child pages and reading a unique existing child before creating or updating it. Stop on ambiguous, multiple or conflicting matches. Fetch the child by ID to confirm history first. Then patch the record, including the link, and fetch the record by ID. Skip confirmed steps. Stage the Tasks parent ID and exact final row in `index` for the `done` flag. Confirm the row by fetching the parent after record confirmation. Resume only the index step once the record is confirmed. A write receipt is not confirmation. Leave the session when done; pending entries remain.
