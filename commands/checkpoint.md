---
name: checkpoint
description: Update the same Outline task record after a verified milestone.
---

Run the worklog-persist skill's **checkpoint** step. Follow its proactive checkpoint protocol.

The idempotency key = project + task slug. Redact via `scripts/redact.py`; express each decision as `<decision>, because <reason>`. If a target is missing, run start, never skip the write. Compact an oversized record as in the skill's "Compacting an oversized record". The record's line in the `Tasks` parent body carries the status flag. Each child includes `Record: [<slug>](<record url>)`.

Resolve identity and confirm the existing record ID. If the record or its parents are missing, run **start** first. Never duplicate the record. Watch it using the SessionStart session ID. Stage each material result, including decisions, reasons, blockers, evidence scope and unchecked criteria, with a redacted child body and all changed state sections except Checkpoints. Label claims verified, inferred, unverified or blocked. Dispatch is not completion.

Inspect ordered pending entries, then reconcile the oldest first. Read all child pages before creating, and read a unique existing child by ID. Stop on ambiguity, multiple matches or conflicting content. After ambiguous failure, discover again. Confirm the child by fetching it before patching the record. Fetch the record by ID after patching to confirm the sections and link. Skip confirmed steps. For status changes stage the exact Tasks parent ID and final row in `index`; the entry remains pending after record confirmation until a matching Tasks fetch. Resume only the index step after record confirmation. Never treat a write receipt as confirmation. Follow the skill's hold, resume and transient-failure rules.
