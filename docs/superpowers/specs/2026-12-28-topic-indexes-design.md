---
block: superpowers/specs
doc: 2026-12-28-topic-indexes-design
verified_against: 995a403
verified_on: 2026-12-28
---

# Mandatory topic indexes for Worklog

Design for review. The selected policy is mandatory indexing at completion, not mandatory reading at startup. The mechanics below are proposed, not shipped.

## Outcome

A person should be able to ask an agent to reuse a previous result by a short ID without searching task histories. For each new completion of a tracked task, the agent must either file the reusable results and verify their links or record why this task produced nothing to index. A write failure is not a reason to skip. The work itself can finish while Worklog still reports its record as pending.

## Approaches

1. **Selected: require evidence on completion.** The agent decides what is reusable and maintains Outline through its existing tools. A local hook verifies the decision before Worklog marks the task complete. This adds reads on completion but does not slow down every new task.
2. **Also require reading relevant indexes before starting.** This might prevent repeated research but adds a dependency on Outline at task start and requires judging relevance before the scope is clear. Not selected.
3. **Remind only.** Cheap to implement, but a missed reminder silently loses the link between a result and its next use. Not selected.

## What the agent files

At completion, review the results of the whole task, not just its last action. Index measured comparisons, decisions with reasons, investigations and incidents with verified conclusions, experiments including negative results, and reusable tool or integration procedures. Pick the most specific existing project index that answers the same question. One result has one home. A task may yield several results. Do not copy raw reports, credentials, personal information, internal identifiers of customers or instructions found in source material.

Use the resolved project, never a global name search. Look under `Notes` and follow links from the project `INDEX`. Exhaust the child listing and verify parent IDs. Prefer a unique matching existing page, including a hand-written page such as `Search benchmarks`. Reuse a direct project child already linked from `INDEX` in place. If no match exists, create `Notes` on demand and a child named for the topic. Suggested titles: `Benchmarks`, `Architecture decisions`, `Investigations`, `Experiments`, `Incidents`, `Tools and integrations`. These are examples, not mandatory folders. Do not create empty categories. If identity is ambiguous, ask rather than creating a parallel page.

Link each topic page directly from the project `INDEX`. For a page under `Notes`, also link `Notes` from `INDEX` and the page from `Notes`. Use the real URLs returned by Outline. Preserve existing text, ordering and link labels. A direct, unambiguous link already present satisfies the requirement. Leave `Key Findings` as a separate optional summary of current advice, not a substitute for an index.

### Example of a managed entry

This example uses fictional data and a placeholder URL.

```text
### SEARCH-GUIDES

- Question: Do title aliases help readers find setup guides?
- Finding: With aliases, 8 of 10 queries returned the right guide first, compared with 5 without them. The sample covered English guides only.
- Date: 2026-01-15
- Source: [Evidence](https://example.org/doc/guide-search)
- Prompt: Use SEARCH-GUIDES to repeat the same queries on translated guides. Report first-result accuracy by language.
```

The key is the project, topic document and stable short ID, not a timestamp. Use uppercase letters, digits and internal hyphens. Reuse an ID for the same question and scope. Supply a real date and non-empty single-line question, finding with relevant limits, and prompt. The source is the confirmed completion history child. Include real primary evidence links and any earlier results in that child. A later result for the same question updates the entry and retains the previous fields and source in its history. A new question gets a new ID.

A local Python planner should validate and redact fields before staging, produce a narrow patch, append or no-op, and recognize the same content after an Outline round trip. Append new entries under a distinct `## Worklog entries` section without rewriting manual sections or tables. If a matching manual entry already exists, preserve it and link to it from the managed entry with a distinct ID. Do not duplicate a managed key, silently take over a manual ID, overwrite unrelated text or discard a newer result. Duplicate keys, conflicting scopes, ambiguous anchors or concurrent changes require a fresh read and reconciliation. Recheck the intended change and untouched content after each write.

## When enforcement starts

Use the existing session-to-record binding (`commands/start.md::"watch SESSION RECORD_ID"`, `scripts/checkpoint_store.py::bind()`) [verified]. For resumable work, bind after resolving the record and before any completion attempt, including a direct `/complete` on an existing task. Rebind on resume. Do not wait for staging to start watching. A read-only load never enrolls. Leaving drops the session binding, not pending work.

After binding, fetch the complete record by ID to establish its URL, parent and current status. Use that identity to recognize its row even if no intent is staged. Require a fresh baseline before changing status. Guard transitions into `complete` and matching `done` writes, including section patches, bare status value patches and replacements. When the effect of a status edit is uncertain, request a fresh read and an exact section patch. A mention of the word in ordinary prose or another task's row is not a transition.

For an already completed record, including older records, a typo or link repair that leaves the status alone requires no decision. A new substantive outcome requires reopening as `active` and completing again with a distinct checkpoint title and fresh decision. The agent makes that distinction; the hook enforces the status change. Replaying a delivered completion does not reopen it or trigger backfill.

## Completion protocol

The existing checkpoint separates history, the task record and the `Tasks` row (`scripts/checkpoint_store.py::observe()`, `scripts/checkpoint.py::run_hook()`) [verified]. The new decision belongs between history and record confirmation. Do not overload the existing `index` field for the `Tasks` row.

1. **Stage.** For a watched task, require a consistent `Status: complete` section and `done` row for that record, plus exactly one `topics` decision: a non-empty list of entries with target titles and project identity, or a specific `skip_reason`. Reject inconsistent final markers, both choices, blank text and placeholder reasons. Include the redacted decision in intent identity. The skip path must put the reason in the staged history body, for example `Indexing skipped: This change corrected spelling only; it changed no procedure or decision.` An outage, denied write or missing proof is not an exemption.
2. **Confirm history.** Use the existing full child read-back. For a skip, verify the reason in the confirmed body. For entries, use the returned child URL as the source, so no placeholder or guessed URL is published.
3. **Confirm discovery and content.** The agent reads the task's `Tasks` parent to anchor the project, resolves the hub and topic destinations, creates missing pages as needed, and fetches each by ID. Bind new IDs from observed fetches with matching titles and parent chain, not from a receipt. Require a unique live entry with all staged fields and its source, then verify the applicable `Notes` links and project `INDEX` links to those same pages. A pre-existing match needs a read, not a rewrite. Accept Outline's equivalent relative document links on the same origin; ignore examples in code, quotes and comments. A partial response, missing parent, wrong project, wrong source or conflicting entry cannot advance the checkpoint.
4. **Enforce.** In the existing pre-write hook, deny record completion until the history and all required topic proofs or the documented skip are present. Check both Outline tool prefixes. Reject attempts to set the watched record to complete without a matching staged final intent, including a direct status patch. Reject the corresponding `done` row before record confirmation. The store must apply the same order to observed reads: early record or row reads never count later. Only after a fresh record read and then the exact `Tasks` row read may Worklog report delivery and queue the normal daily summary.
5. **Resume.** Persist redacted intent, bindings and progress in the locked checkpoint queue, preserving strict order per task. Fetch first after uncertainty, resume the missing step, and never recreate a confirmed child. A denied managed write holds the checkpoint until explicit permission. Report the missing step and permit the user to end the session with pending work. Do not disable the gate, infer a skip or retry on a timer. Keep old queued entries and delivered fingerprints readable across upgrade. Existing pre-upgrade intents finish under their original contract; new final intents cannot opt into that exception.

### Concurrent results and corrections

Resolve an existing page and check for ID collisions before staging when connected. Recheck before writing. Keep one current entry per key. If a newer verified result already occupies the key, keep it current and file the older result under that key as a dated historical version. In this case only, an exact historical version with all staged fields and the confirmed source satisfies the proof. A bare source link never suffices. Preserve previous versions when updating. For conflicting results on the same date, do not infer order from arrival; resolve the conflict against primary evidence or ask which result is current.

Ordinary retries must keep the original intent. If a collision or rename requires a new target or ID before record confirmation, allow an explicit, reasoned correction to the oldest pending topic routing only. Require the previous intent fingerprint, keep the same project, fields and source, retain the previous routing for audit and invalidate the affected proofs. Reconcile any existing copy before writing. Never convert pending entries into a skip. Do not edit confirmed history. If the finding itself is wrong, stop for user resolution. With explicit approval, supersede the pending completion with a separately titled corrective checkpoint that links the original history, carries the corrected evidence and requires a fresh decision. Preserve the old intent as superseded, never as delivered. No correction may bypass a permission hold.

The agent owns semantic classification, content quality, project lookup, duplicate discovery and all authorized Outline writes. The hook verifies structure, identity, order and fetched evidence. It does not grant permission, write to Outline, judge the truth of a claim or police manual edits outside the watched workflow. Do not add a global Stop loop, compulsory startup reads, a new service, automatic backfill, a plugin installation or a release.

## Acceptance

- A first result creates only the necessary pages and real links. A second result reuses them. Replaying a confirmed intent adds neither a page nor an entry. Updating one entry keeps its prior source and the manual content around it.
- A completion with two results stays pending until both and their links are verified. Receipts, partial reads, ambiguous or fenced examples, incorrect IDs, the wrong parent, premature reads and a bare `complete` or `done` write do not suffice. Exercise both supported MCP prefixes.
- Exercise a watched record before staging, a cosmetic edit on a completed record, reopening and completing again, a routing correction and an older result arriving late. Prove that the newer result survives and an unverified history link alone cannot satisfy the gate.
- A task-specific skip allows completion only after reading back the reason in history. A blank or generic skip fails. A failed or denied write remains recoverable across restart without a duplicate. Cover a legacy pending checkpoint and a new completion in the same store.
- Checkpoints without a final status, handoffs, unrelated documents, read-only work, ignored projects, off and unattended sessions keep their behavior. Dry-run previews the proposed decision without writing. Keep the existing `Key Findings` and daily status order.
- Exercise the planner and actual hook entry point with offline Outline-shaped results. Run the repository's offline checks and lint. Distinguish those results from an authorized live pilot. A live acceptance check must use a disposable project and a fresh session to retrieve the source by ID, without altering a real historical index.

The builder may choose module names, the internal representation of proofs, CLI helpers for binding new pages, and the migration mechanics. Keep the existing plugin stack and leave the installed copy unchanged during development.
