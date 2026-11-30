#!/usr/bin/env python3
"""Stop hook for worklog-persist.

Reads the Claude Code Stop-hook JSON on stdin (`session_id`, `transcript_path`,
`cwd`, `stop_hook_active`). When work has shipped since the last Outline write in
this transcript, prints `{"decision":"block","reason":...}` so
the model gets one more forced turn to persist state via the worklog-persist
skill. Otherwise prints nothing. Always exits 0: this hook must never crash a
session or turn an internal error into a stuck stop.

Every block costs the user a turn, so the bar is high: only a Bash command that
ships work counts (`SHIP_RE`: git push, gh pr create or merge, a release,
publish or deploy). A local commit is not shipping: it is cheap to redo and
happens many times per task. Edits and long runs of tool calls never block on
their own. The hook stays quiet for `WORKLOG_STOP_COOLDOWN_MIN` minutes after a block
or an Outline write, and never blocks a session nobody is watching (`claude -p`,
SDK runs).

Stop fires at the end of every turn, so a decline ("trivial, stopping") must not
be re-blocked forever: each block records the id of the last tool_use it saw, in a
per-session marker file, and later stops only look at tool_uses after that id (or
after the last Outline write, whichever is later). If the marker id is no longer
found in the transcript, it is treated as absent and the hook falls back to the
last write, as if there were no marker at all. A block that cannot be recorded
(no `session_id`, no tool_use id, an unwritable state dir) would repeat on every
turn, so the hook allows the stop instead.

The transcript is evaluated first, with no subprocess call. `resolve-context.sh`
only runs once the hook has already decided to block, since it is the one part of
this hook slow and fallible enough (plugin config YAML, subprocess) to be worth not
paying for on every silent turn. If it fails, the hook still blocks, just with a
reason that carries no world context.

Usage: stop_guard.py < stop-hook-input.json
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUTLINE_TOOL_RE = re.compile(r"(mcp__(?:outline|plugin_worklog-persist_outline)__)(create_document|update_document|fetch)")
TASK_HEADINGS = (
    "Objective", "Status", "Decisions", "Verified facts", "Blockers",
    "Next action", "Checkpoints", "Related",
)
# A command that ships work. git push behind any number of `-C <dir>` /
# `-c key=value` options (`\b...\b(?!-)` skips `push-tree`, a dry run is not a
# push), a PR opened or merged, a release, a package publish, or a deploy.
_GIT_OPT = r"(?:-C\s+\S+|-c\s+\S+=\S+)"
SHIP_RE = re.compile(
    rf"\bgit\b(?:\s+{_GIT_OPT})*\s+push\b(?!-)(?![^;&|\n]*--dry-run)"
    r"|\bgh\s+pr\s+(?:create|merge)\b"
    r"|\bgh\s+release\s+create\b"
    r"|\b(?:npm|pnpm|yarn|cargo|uv|poetry|gem)\s+publish\b"
    r"|\btwine\s+upload\b"
    r"|\bmake\s+(?:release|deploy)\b"
    r"|\b(?:vercel|netlify|fly|flyctl|firebase|wrangler|railway|serverless|sls)\s+deploy\b"
    r"|(?:^|[\s;&|/])(?:release|deploy)\.sh\b"
)
DEFAULT_COOLDOWN_MIN = 90
# Claude Code's CLAUDE_CODE_ENTRYPOINT for `claude -p` and the Agent SDKs.
UNATTENDED_ENTRYPOINTS = {"sdk-cli", "sdk-ts", "sdk-py"}
SESSION_ID_BAD_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")


def persistence_is_off():
    r = subprocess.run(
        ["bash", str(HERE / "persistence-state.sh"), "status"],
        capture_output=True, text=True, timeout=10,
    )
    return r.stdout.strip() == "off"


def resolve_context(cwd):
    r = subprocess.run(
        ["bash", str(HERE / "resolve-context.sh")],
        cwd=cwd, capture_output=True, text=True, timeout=10,
    )
    return json.loads(r.stdout)


def env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def is_unattended():
    """True when no human watches this session, so a forced turn helps nobody.

    Claude Code puts CLAUDE_CODE_SESSION_ATTENDED ("0" or "1") in each hook's
    environment. Without it, fall back to the entrypoint. With neither, assume a
    human is there.
    """
    attended = os.environ.get("CLAUDE_CODE_SESSION_ATTENDED")
    if attended in ("0", "1"):
        return attended == "0"
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") in UNATTENDED_ENTRYPOINTS


def nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def markdown(value):
    return value.replace("\r\n", "\n").strip("\n")


def task_body(body):
    lines = body.splitlines()
    if not lines or not lines[0].startswith("Repo: ") or not lines[0][6:].strip():
        return False
    date = next((line.strip() for line in lines[1:] if line.strip()), "")
    return (re.fullmatch(r"Last updated: \d{4}-\d{2}-\d{2}", date)
            and tuple(line[3:].rstrip() for line in lines if line.startswith("## ")) == TASK_HEADINGS)


def write_request(action, args):
    if not nonempty_string(args.get("text")):
        return False
    if action == "create_document":
        return (nonempty_string(args.get("title"))
                and nonempty_string(args.get("parentDocumentId"))
                and task_body(markdown(args["text"])))
    if not nonempty_string(args.get("id")):
        return False
    mode = args.get("editMode", "replace")
    if mode == "replace":
        return task_body(markdown(args["text"]))
    return (mode == "patch" and nonempty_string(args.get("findText"))
            and markdown(args["text"]) != markdown(args["findText"]))


def decode_outline_result(content):
    """Read the JSON metadata block separately from any Markdown body blocks."""
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list) or not content or any(
        not isinstance(block, dict) or block.get("type") != "text"
        or not isinstance(block.get("text"), str) for block in content
    ):
        return None
    try:
        payload = json.loads(content[0]["text"])
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload, [block["text"] for block in content[1:]]


def result_matches_write(action, args, expected_id, payload, body_blocks):
    doc = payload.get("document")
    if not isinstance(doc, dict) or doc.get("id") != expected_id:
        return False
    body = "\n".join(body_blocks) if body_blocks else doc.get("text")
    if not nonempty_string(body):
        return False
    body = markdown(body)
    if not task_body(body):
        return False
    expected = markdown(args["text"])
    if action == "create_document":
        return (doc.get("title") == args["title"]
                and doc.get("parentDocumentId") == args["parentDocumentId"]
                and body == expected)
    if args.get("editMode") != "patch":
        return body == expected
    # Match complete lines, excluding the replacement itself when checking the old text.
    before, found, after = f"\n{body}\n".partition(f"\n{expected}\n")
    old = f"\n{markdown(args['findText'])}\n"
    return bool(found) and old not in before + "\n" and old not in "\n" + after


def load_transcript(transcript_path):
    """Return main-chain tool uses and the last confirmed write's tool_use index."""
    tool_uses = []
    pending = {}
    writes_by_record = {}
    confirmed = set()
    rejected = set()
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain") is True:
                continue
            kind, message = rec.get("type"), rec.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                continue
            for item in message["content"]:
                if not isinstance(item, dict):
                    continue
                if kind == "assistant" and item.get("type") == "tool_use":
                    name, args, tid = item.get("name"), item.get("input", {}), item.get("id")
                    if not nonempty_string(name) or not isinstance(args, dict):
                        continue
                    match = OUTLINE_TOOL_RE.fullmatch(name)
                    if match and not nonempty_string(tid):
                        continue
                    idx = len(tool_uses)
                    tool_uses.append((name, args, tid, rec.get("timestamp")))
                    if not match:
                        continue
                    prefix, action = match.groups()
                    if action == "fetch":
                        record_id = args.get("id")
                        if args.get("resource") == "document" and nonempty_string(record_id):
                            write_idx = writes_by_record.get((prefix, record_id))
                            if write_idx is not None:
                                pending[tid] = (action, write_idx, record_id)
                    elif write_request(action, args):
                        record_id = args["id"] if action == "update_document" else None
                        pending[tid] = (action, idx, record_id)
                        if record_id is not None:
                            writes_by_record[prefix, record_id] = idx
                elif kind == "user" and item.get("type") == "tool_result":
                    tid = item.get("tool_use_id")
                    active = pending.pop(tid, None) if nonempty_string(tid) else None
                    if active is None:
                        continue
                    action, idx, record_id = active
                    if item.get("is_error") or item.get("isError"):
                        if action != "fetch":
                            rejected.add(idx)
                        continue
                    decoded = decode_outline_result(item.get("content"))
                    if decoded is None:
                        continue
                    payload, body_blocks = decoded
                    if payload.get("error") or payload.get("isError") or payload.get("success", True) is not True:
                        if action != "fetch":
                            rejected.add(idx)
                        continue
                    name, args, _, _ = tool_uses[idx]
                    prefix, write_action = OUTLINE_TOOL_RE.fullmatch(name).groups()
                    if action == "create_document":
                        # Create receipts assign the ID but don't contain the saved body.
                        record_id = payload.get("id")
                        if (payload.get("success") is True and nonempty_string(record_id)
                                and payload.get("title") == args["title"]):
                            writes_by_record[prefix, record_id] = idx
                    elif result_matches_write(write_action, args, record_id, payload, body_blocks):
                        confirmed.add(idx)
    # A later fetch can confirm the write, but doesn't advance its shipment cutoff or cooldown.
    return tool_uses, max(confirmed - rejected, default=-1)


def marker_index(tool_uses, marker_id):
    """Index of the tool_use whose id matches the marker, or None if not found."""
    if marker_id is None:
        return None
    for idx, (_name, _input, tid, _ts) in enumerate(tool_uses):
        if tid == marker_id:
            return idx
    return None


def state_stop_dir():
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "worklog-persist" / "stop"


def marker_path(session_id):
    """Path recording the last tool_use id this session was already blocked for.

    None when `session_id` is missing or empty, or sanitizes to nothing: the
    marker feature is skipped rather than guessing at a shared file.
    """
    if not isinstance(session_id, str) or not session_id:
        return None
    sid = SESSION_ID_BAD_CHARS_RE.sub("", session_id)
    return state_stop_dir() / sid if sid else None


def read_marker(session_id):
    """The last tool_use id already shown for this session. None on any failure."""
    path = marker_path(session_id)
    if not path:
        return None
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    return raw or None


def write_marker(session_id, tool_use_id):
    """Record the last tool_use id shown. False when it could not be recorded.

    The file's mtime doubles as the time of the last block.
    """
    path = marker_path(session_id)
    if not path or tool_use_id is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(tool_use_id))
    except OSError:
        return False
    return True


def last_block_time(session_id):
    """Epoch seconds of this session's last block, or None."""
    path = marker_path(session_id)
    if not path:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def parse_timestamp(value):
    """Epoch seconds for a transcript record's ISO timestamp, or None."""
    if not isinstance(value, str):
        return None
    try:
        # fromisoformat only accepts a trailing "Z" from Python 3.11.
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def has_shipped(subset):
    """True when a Bash tool_use in `subset` ran a command matching SHIP_RE."""
    for name, tool_input, _id, _ts in subset:
        if name == "Bash":
            command = tool_input.get("command")
            if isinstance(command, str) and SHIP_RE.search(command):
                return True
    return False


def build_reason(identity):
    lead = ("Work was pushed or shipped since the last Outline write. Run the "
            "worklog-persist skill: checkpoint for ongoing work, handoff if the "
            "session is ending or blocked, or complete if the task is done.")
    trivial = "If the work was trivial and not worth a record, say so in one line and stop."
    if identity is None:
        where = "Context could not be resolved here; the skill resolves the path itself."
        return " ".join([lead, where, trivial])
    world = identity.get("world") or "UNRESOLVED"
    error = identity.get("config_error")
    if error and not error.startswith("config not found:"):
        # Parser details can include YAML values. Keep them out of the hook prompt.
        where = f"{error.partition(':')[0]}. Check the local config before writing to Outline."
    elif world == "UNRESOLVED":
        where = ("World is unresolved for this project. Run the onboarding flow "
                 "(/setup) before writing anything.")
    else:
        where = (f"Resolved context: world `{world}`, "
                 f"project `{identity.get('project')}`, "
                 f"tasks path `{identity.get('tasks_path')}`.")
        if identity.get("world_source") == "path-root":
            where += (" (world inferred from the directory; if that is wrong, "
                      "run /setup to declare the repo)")
    return " ".join([lead, where, trivial])


def run(data):
    if data.get("stop_hook_active"):
        return None
    if is_unattended():
        return None
    if persistence_is_off():
        return None

    transcript_path = data.get("transcript_path")
    if not transcript_path or not os.path.isfile(transcript_path):
        return None

    cooldown_sec = env_int("WORKLOG_STOP_COOLDOWN_MIN", DEFAULT_COOLDOWN_MIN) * 60

    tool_uses, last_write = load_transcript(transcript_path)
    session_id = data.get("session_id")
    found = marker_index(tool_uses, read_marker(session_id))
    start = max((found + 1) if found is not None else 0, last_write + 1)
    subset = tool_uses[start:]
    if not has_shipped(subset):
        return None

    # Skipped work is not lost: the marker stays put, so it counts at the next stop.
    write_time = parse_timestamp(tool_uses[last_write][3]) if last_write >= 0 else None
    now = time.time()
    # A time ahead of the clock would mute the guard until long after it; ignore it.
    recent = [t for t in (last_block_time(session_id), write_time) if t is not None and t <= now]
    if recent and now - max(recent) < cooldown_sec:
        return None

    # Only reached when about to block: resolve-context is the slow, fallible part
    # (plugin config YAML, a subprocess), not worth paying for on every silent turn.
    try:
        identity = resolve_context(data.get("cwd") or ".")
    except Exception:  # noqa: BLE001 - a failed lookup still blocks, just generically
        identity = None
    if identity and identity.get("ignored"):
        return None

    if not write_marker(session_id, tool_uses[-1][2]):
        return None
    return {"decision": "block", "reason": build_reason(identity)}


def main():
    try:
        data = json.load(sys.stdin)
        result = run(data)
    except Exception:  # noqa: BLE001 - any internal error must allow the stop
        return 0
    if result:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
