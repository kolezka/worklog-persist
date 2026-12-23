---
block: persistence-protocol
doc: CONTRACTS
verified_against: ac465cd
verified_on: 2026-11-20
---

# Contracts

Durable interfaces of the skill, the commands and the two helper scripts. See
[`../CONVENTIONS.md`](../CONVENTIONS.md) for the citation and `enforcement:`
format.

---

## The skill is the single operational contract

`skills/worklog-persist/SKILL.md::"This skill is the operational contract"`
[verified]. The eight command files exist and each names its verb: `load`,
`start`, `checkpoint`, `handoff`, `complete`, `dry-run`, `off`, `setup`
[verified]. Six bodies say "Run the worklog-persist skill's" plus their own step, for
instance `commands/handoff.md::"Run the worklog-persist skill's"` [verified];
`commands/dry-run.md::"in **dry-run** mode"` points at the skill's dry-run mode,
and `/off` runs `scripts/persistence-state.sh` without the skill [verified].
Rules stay in `skills/worklog-persist/SKILL.md`, so a rule only needs to change
there once [inferred: one canonical file, short pointers].

enforcement: `tests/test_structure.sh::"all 8 verb commands present"` checks
only that the eight files exist, not that their bodies still defer to the
skill (test suite only).

`commands/show.md` and `commands/search.md` are extra files, not lifecycle verbs. `/show`: it never runs the skill, and
its body forbids any Outline call (`commands/show.md::"Do not call any Outline tool"`)
[verified]. The native panel runs the eight verbs above by name through
`$.command.run`, so renaming a command file removes that action from the panel.

enforcement: `tests/worklog-panel.test.tsx::"actions come from the command list; a missing one is not offered"`
  (test suite only, fixtures).

---

## MCP tool discovery: two possible prefixes, never assumed

The Outline tools are `list_collections`, `create_collection`, `list_documents`,
`fetch`, `create_document`, `update_document`, `move_document`
(`skills/worklog-persist/SKILL.md::"Their prefix depends on"`)
[verified]. Their prefix is `mcp__outline__*` when a user, project or local scope
also configures an `outline` server, or
`mcp__plugin_worklog-persist_outline__*` when only the plugin's own server
definition exists, because Claude Code connects once per matching server
definition rather than exposing both
(`skills/worklog-persist/SKILL.md::"Claude Code then connects once"`)
[verified]. Which case applies depends on `.mcp.json`, owned by
[`packaging`](../packaging/CONTRACTS.md); this block only names both outcomes and
never assumes one, one sentence and a link per
[`../CONVENTIONS.md`](../CONVENTIONS.md) [inferred]. The skill instructs
discovery by keyword, not by hardcoding either string:
`skills/worklog-persist/SKILL.md::"Find them with ToolSearch"` and
`skills/worklog-persist/SKILL.md::"Never assume"` [verified]. None of
the eight `commands/*.md` files contains the literal string `mcp__`, so they
cannot hardcode the wrong one; they name only the tool verbs and defer prefix
discovery to the skill [verified].

Background on why Claude Code exposes only one prefix per logical server:
[Claude Code MCP docs](https://code.claude.com/docs/en/mcp) [assumption: external
source, not re-verified against the running product for this pin].

enforcement: `tests/test_structure.sh::"skill handles both MCP tool prefixes"`
asserts the skill text names the plugin-scoped prefix and does not hardcode a
`select:mcp__outline__` filter (test suite only; nothing checks this at agent
run time).

---

## Identity resolution: `scripts/resolve-context.sh`

Invoked as `skills/worklog-persist/SKILL.md::"bash ${CLAUDE_PLUGIN_ROOT}/scripts/resolve-context.sh"`
[verified]. The shell file is a thin wrapper that execs
`scripts/resolve_context.py` (`scripts/resolve-context.sh::"Thin wrapper"`)
[verified]. `scripts/resolve_context.py::main()` prints one JSON object with
these keys: `repo`, `repo_root`, `project`, `world`, `world_source`,
`candidate_worlds`, `ignored`, `branch`, `worktree`, `task_slug`,
`root_collection`, `root_collection_source` (`config` or `default`), `world_collection`, `world_collections`, `global_collection`, `archive_collection`, `kb_path`,
`tasks_path`, `record_path`, `status_path`, `config`, `config_path`, `config_error` [verified]. `status_path` is the world's daily status parent, `<World>/status-reports` or `<collection>/status-reports`, and null whenever `kb_path` is null or the repo is ignored; a project `kb_folder` never moves it (`scripts/resolve_context.py::"The daily status belongs to the world"`) [assumption].

When available, `uv` runs the resolver with pinned PyYAML independent of the
caller's environment; otherwise the wrapper uses `python3` on `PATH` [verified].
On an unreadable or malformed config, `kb_path`, `tasks_path` and `record_path`
are null even for an env world [verified]. A missing config still permits the
env fallback [verified].

enforcement: `tests/test_context.sh::"resolver owns its YAML dependency"` and
`tests/test_context.sh::"unreadable config has no write paths"` (test suite only).

- `repo_root` is the main checkout, also from a linked worktree
  (`scripts/resolve_context.py::canonical_repo()`) [verified].
- `project` is the config `name` of a declared repo, else the basename of the
  `origin` remote with `.git` stripped, else the main checkout directory name
  (`scripts/resolve_context.py::"remote", "get-url", "origin"`) [verified].
  Outside any git repo it is `workspace`
  (`scripts/resolve_context.py::"workspace"`) [verified].
- `world` has four tiers [verified]:
  1. the repo is declared in the config (`world_source` = `config`);
  2. `$WORKLOG_WORLD` (`env`, `scripts/resolve_context.py::"WORKLOG_WORLD"`);
  3. path root (`path-root`): the config world whose declared repos' common
     ancestor is the deepest ancestor-or-equal of this repo; a tie between two
     different worlds at that depth gives nothing
     (`scripts/resolve_context.py::path_root_world()`);
  4. the sentinel `UNRESOLVED` (`fallback`).

  An ignored repo takes no world from tiers 2 or 3 [verified]. No other env var
  or file sets it: only the one config is read [verified].
- `candidate_worlds` lists the world names declared in the config [verified].
- `kb_path` is the config `kb_folder` when set, else
  `<root_collection>/<world>/<project>`, and `None` while the world is
  `UNRESOLVED` [verified]. `tasks_path` and `record_path` hang off it.
- A world with its own `collection` in the config is that collection: `kb_path`
  is `<collection>/<project>` with no world folder, `root_collection` reports that
  collection and `root_collection_source` is `config`
  (`scripts/resolve_context.py::world_collection()`) [verified]. This holds for
  every world tier, so `env` and `path-root` worlds use it too [verified].
  `world_collection` is that collection or `None`; `world_collections` maps every
  config world that has one to its collection [verified].
- `config` is the path that was read, or `None`; `config_path` is where the
  config is looked for, also when it does not exist; `config_error` says why no
  config was used (`not found`, `unreadable`, `malformed`), or is `None`
  (`scripts/resolve_context.py::load_config()`) [verified].
- `task_slug`, when given, must match `scripts/resolve_context.py::SLUG_RE`
  (kebab-case, optionally ticket-prefixed like `AD-163-uat-checklist`), or the
  script exits `2` with a message on stderr
  (`scripts/resolve_context.py::"invalid task slug"`) [verified].

enforcement: `tests/test_context.sh::"WORKLOG_WORLD honored"`,
`tests/test_context.sh::"config identity"`,
`tests/test_context.sh::"worktree identity"`,
`tests/test_context.sh::"ignored beats WORKLOG_WORLD"`,
`tests/test_context.sh::"path-root: deepest root wins"`,
`tests/test_context.sh::"equal-depth tie is ambiguous"`,
`tests/test_context.sh::"ignored beats path-root"`,
`tests/test_context.sh::"non-git project workspace"`,
`tests/test_context.sh::"old coupling ignored"`,
`tests/test_context.sh::"own collection: declared project"`,
`tests/test_context.sh::"own collection: path root"`,
`tests/test_context.sh::"own collection: env world"` and
`tests/test_context.sh::"invalid slug rejected"` (test suite only, via
`make check`, not on every invocation of the script).

---

## Plugin config file

The resolver reads one YAML file: `$WORKLOG_CONFIG`, else
`~/.config/worklog-persist/config.yaml`
(`scripts/resolve_context.py::config_path()`) [verified]. It is parsed with
PyYAML's `safe_load`; without PyYAML the resolver reports
`scripts/resolve_context.py::"PyYAML is not installed"` in `config_error` and
does not crash [verified]. The shape it reads:

- `outline:` with `root_collection`, `global_collection`, `archive_collection`.
  A missing key keeps `scripts/resolve_context.py::DEFAULT_OUTLINE` [verified],
  a neutral placeholder (`"Worklog"`, `"Claude's Notebook"`, `"Archive"`), never
  one operator's real collection name [verified]. An operator who wants their
  own naming sets `outline.root_collection` (and the other two keys, if wanted)
  in their config; see [`README.md`](../../README.md#kb-structure-and-routing) for the exact
  block to add.
- `worlds:`, a list of `{name, collection?, projects}`. `collection`, when set,
  names the Outline collection that holds the world instead of a folder under
  `root_collection`; it must be a string [verified]. `projects` is a list of
  `{name, repo, kb_folder?}`. `repo` is matched after `~` expansion and symlink
  resolution (`scripts/resolve_context.py::expand()`) [verified].
- `ignore:`, a list of dirs: a repo equal to or below one of them is `ignored`
  [verified].

Any other key is ignored. A file with the wrong shape is rejected whole by
`scripts/resolve_context.py::shape_error()` and reported in `config_error`, never
raised [verified].

enforcement: `tests/test_context.sh::"malformed config"`,
`tests/test_context.sh::"unparseable config"`,
`tests/test_context.sh::"non-string collection is malformed"`,
`tests/test_context.sh::"missing config reported"`,
`tests/test_context.sh::"default config path"` and
`tests/test_context.sh::"no PyYAML"` (test suite only).

---

## Config writer: `scripts/config-add.sh`

The only sanctioned writer of the config. A thin wrapper
(`scripts/config-add.sh::"Thin wrapper"`) around `scripts/config_add.py::main()`,
which writes the same file the resolver reads (it imports
`scripts/resolve_context.py::config_path()`) [verified]. Three subcommands:

- `project --world W --name N --repo PATH [--kb-folder F]` declares a repo
  (`scripts/config_add.py::add_project()`) [verified];
- `ignore --repo PATH` marks a repo as having no Outline folder
  (`scripts/config_add.py::add_ignore()`) [verified];
- `world --name W --collection C` gives a world its own collection, adding the
  world when it is missing; the same value twice is a no-op and a different
  existing collection is refused with exit `1`
  (`scripts/config_add.py::set_world_collection()`) [verified].

Behaviour [verified, from the code and `tests/test_config_add.sh`]:

- A missing file and its parent dirs are created. Existing entries and keys are
  kept; YAML comments are not.
- `repo` is stored as the resolved absolute path. A path in a linked git
  worktree is stored as the same path in the main checkout
  (`scripts/config_add.py::main_checkout()`, reusing
  `scripts/resolve_context.py::canonical_repo()`), which is what the resolver
  matches. A declare from the worktree and one from the main checkout are the
  same entry. The top level is found with `os.path.samefile`, so on a
  case-insensitive disk a path typed in another case has its git top level
  stored in the on-disk case; a subpath below the top level keeps the case it
  was typed in. A path that cannot be related to its top level is refused with exit `2`. With
  no `git` binary the path is stored as given.
- Stored repo paths (projects and `ignore`) are compared through the same
  mapping (`scripts/config_add.py::canonical()`), so an entry an older version
  stored under a worktree path, or in another case, still counts as that repo.
  Git runs only for a stored path inside a linked worktree or spelled in
  another case than the disk holds (`scripts/config_add.py::needs_mapping()`);
  any other path already is its main checkout.
- The same entry again is a no-op: exit `0`, `no change` on stdout, file
  untouched. The exception: when the stored spelling differs from the
  canonical path (a worktree path, or another case on a case-insensitive
  disk), the entry is rewritten to the canonical path, because the resolver
  never matches the old spelling. If an entry with the canonical path already
  exists, the other spellings are dropped instead, so no entry is duplicated.
  The same holds for `ignore` entries.
- A repo already declared differently (another world, name or `kb_folder`), a
  declared repo passed to `ignore`, or an ignored repo passed to `project`:
  exit `1`, nothing written.
- A file that does not parse or fails `scripts/resolve_context.py::shape_error()`:
  exit `1`, file left byte-identical.
- No PyYAML: exit `1`, nothing written.
- A world or project name that is empty or holds `/`, a `--repo` that is not
  a directory, or a worktree subdir that does not exist in the main checkout:
  exit `2`, nothing written.
- Writes go to a temp file in the same dir, then `os.replace`
  (`scripts/config_add.py::write()`). A symlinked config, or a chain of
  symlinks, is written through: the temp file and the replace happen next to
  the real target, so the link stays a link and the target's mode is kept. A
  symlink loop is not detected; see [GAPS](GAPS.md).

enforcement: `tests/test_config_add.sh` (every bullet above, test suite only,
except `fsync`, the symlink chain and the refusal of a path that cannot be
related to its top level, which no test covers; the case-insensitive case runs
only on a case-insensitive disk). The rule that an agent uses this script and
never edits the YAML by hand is prompt text only
(`skills/worklog-persist/SKILL.md::"never by editing the YAML"`): convention.

---

## Onboarding an unresolved repo

When the resolver gives `UNRESOLVED` (so not a `path-root` match), not `ignored`, and `config_error` is empty
or `config not found`, the skill runs its onboarding flow
(`skills/worklog-persist/SKILL.md::"## Onboarding (unresolved repo)"`)
[verified]. `/setup` runs the same flow (`commands/setup.md::"Onboarding"`)
[verified]. The flow: list the top-level documents under `root_collection`, plus
the worlds in `world_collections`, as the worlds, never hardcoded or cached; ask one question (a world, a new world,
or do not persist, plus the project name); record the answer with
`config-add.sh`; bootstrap a new world with `INDEX` only (no world folder for a
world with its own collection) and then the project folder; re-run the resolver and confirm `kb_path` [verified]. Without Outline it
offers only a typed world or "Skip for this session" and writes nothing to
Outline [verified].

enforcement: convention. The flow is prompt text; no test drives it. The hook
side that asks for it is tested in
[`../session-hook/CONTRACTS.md`](../session-hook/CONTRACTS.md), and the writer
in `tests/test_config_add.sh`.

---

## Secret redaction: `scripts/redact.py`

A stdin-or-file-args-to-stdout filter: `redact(text: str) -> str` applies an
ordered list of regex rules and returns the rewritten text
(`scripts/redact.py::redact()`) [verified]. Rules live in
`scripts/redact.py::_RULES` and run in order so a specific pattern (a GitHub
token, an IBAN) wins over the generic `key=value` catch-all
(`scripts/redact.py::"structured/longer"`) [verified]. Every match becomes
`<REDACTED:kind>`, for example `<REDACTED:api-key>`, `<REDACTED:private-key>`,
`<REDACTED:nip>` (`scripts/redact.py::"<REDACTED:kind>"`) [verified]. `main()`
reads args-as-files or stdin and writes to stdout
(`scripts/redact.py::main()`) [verified].

The skill requires every candidate record body to pass through this filter
before any write:
`skills/worklog-persist/SKILL.md::"Pipe every candidate record body through"`
[verified]. All five write-capable commands repeat the instruction, for example
`commands/start.md::"Pipe the body through"` [verified] and
`commands/checkpoint.md::"Redact via"` [verified].

enforcement: `tests/test_redact.py::test_generic_named_secret()`,
`tests/test_redact.py::test_private_key_block()` and
`tests/test_redact.py::test_url_password()` exercise `redact()` in isolation
(unit test, in the test suite only). Nothing enforces that an agent session
actually pipes a given write through `redact.py` before calling
`create_document` or `update_document`; that step is prompt text only, see
[`GAPS.md`](GAPS.md).

---

## Persisted record identity: idempotency key

The record's identity is `project` + `task_slug`, realized as the document at
`record_path`
(`skills/worklog-persist/SKILL.md::"The record identity is"`) [verified]. Before
creating a record, the commands call `list_documents` scoped to that `Tasks`
folder and match the slug; if found, they `update_document` it instead
(`commands/start.md::"prefer updating the existing record over creating a duplicate"`)
[verified]. `commands/checkpoint.md::"idempotency key = project + task slug"`
names the same rule for the checkpoint step [verified]. A timestamp alone is explicitly
rejected as an identity source:
`skills/worklog-persist/SKILL.md::"Never use a timestamp as document identity."`
[verified].

enforcement: convention. No test drives a real or mocked `list_documents` /
`create_document` round trip against this rule; `tests/test_redact.py` and
`tests/test_context.sh` cover the two helper scripts, not the Outline calls
the skill text describes. See [`../verification/README.md`](../verification/README.md)
for what the test suite as a whole proves.

---

## Record layout: current state in the record, history in child docs

The record at `record_path` holds current state only, in fixed `##` sections
(Objective, Status, Decisions, Verified facts, Blockers, Next action,
Checkpoints, Related), and stays under about 4,000 characters
(`skills/worklog-persist/SKILL.md::"**current state only**"`) [verified]. Each
checkpoint, handoff or completion creates one child document of the record,
titled `<YYYY-MM-DD> <short title>`, with a back-link to the record
(`skills/worklog-persist/SKILL.md::"Checkpoint history: child documents"`)
[verified]. Every link the protocol writes, the back-link and the record's line in
the `Tasks` parent included, is a real Outline link: markdown link syntax with the
url from an Outline response, never `[[<title>]]`, which Outline keeps as plain text
(`skills/worklog-persist/SKILL.md::"Links are real Outline links"`) [verified].

enforcement: `tests/test_structure.sh::"records and checkpoints link with real Outline links"`
(test suite only). In the working-tree protocol, patch the changed sections by ID,
then fetch child and record to confirm intended content; a write receipt is not
confirmation (`skills/worklog-persist/SKILL.md::"Proactive checkpoint protocol"`) [assumption].
Exhaust child pagination and read a unique match before an update; do not write on
ambiguous, multiple or conflicting matches [assumption].

The recovery protocol checks pending state again after a record fetch and
preserves newer sections rather than writing an old patch over them
(`skills/worklog-persist/SKILL.md::"Superseded snapshots"`) [inferred].

enforcement: [session hook read-back](../session-hook/CONTRACTS.md#superseded-current-state-sections)
for confirmation; the agent follows the link-only patch rule by convention.

Each Decisions line reads `<decision>, because <reason>`, one per line, both in
the record and in the checkpoint child
(`skills/worklog-persist/SKILL.md::"<decision>, because <reason>"`,
`commands/checkpoint.md::"<decision>, because <reason>"`,
`commands/start.md::"<decision>, because <reason>"`) [verified].

enforcement: convention. Nothing measures the record size, rejects an appended
history section, or checks that a decision line carries a reason; the rule is
prompt text only.

---

## Project findings

`skills/worklog-persist/SKILL.md::"Project notes and Key Findings"` defines a
project page distinct from the task record and the optional `Notes` parent [verified].
`commands/load.md::"Key Findings"` reads applicable advice without writing;
`commands/handoff.md::"reconcile"` and `commands/complete.md::"reconcile"` permit
verified, evidenced findings after task confirmation [verified].

The local planner accepts the complete page and one scoped candidate and plans
an append, an exact patch, or no change; the agent performs and confirms the
Outline calls (`skills/worklog-persist/SKILL.md::"Plan each edit locally"`) [verified].

enforcement: `tests/test_key_findings.py` (offline planner fixtures),
`tests/test_structure.sh::"does not route Key Findings"` (prompt wiring only).
Evidence quality, freedom from PII, and a fresh session's ability to use an
entry require a project pilot, not just an offline test [inferred].

---

## Date search

`commands/search.md` (`/search`, `commands/search.md::"Read-only."`) runs the read-only
search step in `skills/worklog-persist/SKILL.md::"## Search by date (read-only)"`.
It covers Outline work records and available host conversations, adds no lifecycle
verb and writes no records. [verified at the working tree, uncommitted: HEAD
a572e2e has no `commands/search.md`]

enforcement: convention (no suite checks the command or skill text; `tests/test_structure.sh`
asserts only the eight verbs).

`scripts/search_dates.py::normalize()` returns the object that `scripts/search_dates.py::main()` prints as JSON: `from` (inclusive) and
`until` (exclusive) in UTC, `until_inclusive_ms` (the greatest whole epoch millisecond
below `until`, for hosts whose bounds are inclusive), `end_exclusive`, `timezone`,
`date_from` and `date_to`. Calendar day and range endpoints are inclusive in the given IANA
zone; `--last-days N` is an elapsed N times 24 hours ending at `--now` or the current
instant. The default zone is explicit UTC, never guessed. Invalid, conflicting or reversed
input exits 2 and prints no bounds. [verified at the working tree, uncommitted]

enforcement: `tests/test_search_dates.py::test_inclusive_day_across_dst()`,
`tests/test_search_dates.py::test_inclusive_range()`,
`tests/test_search_dates.py::test_last_seven_days_is_elapsed_time()`,
`tests/test_search_dates.py::test_upper_bound_is_next_local_day_in_autumn()`,
`tests/test_search_dates.py::test_default_timezone_is_explicit_utc()`,
`tests/test_search_dates.py::test_inclusive_host_upper_bound_never_selects_exclusive_boundary()` and
`tests/test_search_dates.py::test_bad_input_fails_without_bounds()` (offline, in `make test`).

The skill separates checkpoint day precision (title date), task `updatedAt` instants and
message event times, and requires each source to be reported as searched, partial or
unavailable. [verified at the working tree, uncommitted]

enforcement: convention. The helper tests do not prove Outline retrieval or host history
availability; the agent must discover the real tool schemas and inspect returned content
at run time.

---

## Availability precondition

Every command opens with an availability check before any read or write:
`skills/worklog-persist/SKILL.md::"confirm the server is connected"` [verified],
and each command file repeats it, e.g.
`commands/load.md::"MCP server is available"` [verified]. On failure, the rule is
to say so once and continue the task without Outline, never to substitute a
local claim of success:
`skills/worklog-persist/SKILL.md::"state once that persistence is"` [verified].
There is no offline read path: `/load` says persistence is unavailable and stops
(`commands/load.md::"say persistence is unavailable and stop"`) [verified].

enforcement: convention. This is prompt text interpreted by the model each
session; no script or test observes whether the agent actually checked
availability before writing.
