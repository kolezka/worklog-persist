---
name: handoff
description: Write a compact handoff state when the session ends, is blocked, or is transferred.
---

Run the worklog-persist skill's **handoff** step and proactive checkpoint protocol. If a target is missing, run start, never skip the write. Compact an oversized record as in the skill's "Compacting an oversized record". The record's line in the `Tasks` parent body carries the status flag. Each child includes `Record: [<slug>](<record url>)`. Resolve the existing record without duplicating it, watch it for resumable work, and stage a redacted child with what is done, what remains, open questions and a record backlink. Stage all changed sections except Checkpoints, including Status (`handoff` or `blocked`), Blockers and the exact Next action. Separate verified, inferred, unverified and blocked claims.

Reconcile pending entries in order. Exhaust child pagination and read a unique existing child before creating or updating; stop on ambiguity or conflict. Fetch the child by ID to confirm history first. Then patch the record, including the link, and fetch the record by ID. Skip confirmed steps. Stage the Tasks parent ID and exact final row in `index` for status changes (`handoff` maps to `doing`, `blocked` to `blocked`); confirm it by fetching the parent after record confirmation. Resume only the index step once the record is confirmed. A write receipt is not confirmation. Follow the skill's hold, resume and transient-failure rules. Leave the session when the task ends; pending entries remain.
