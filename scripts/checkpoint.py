#!/usr/bin/env python3
"""Drive the local outbox. The agent is the only writer to Outline."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # Also work under python -I.
import daily_status
from checkpoint_store import CheckpointStore, CheckpointStoreError
from stop_guard import decode_outline_result, is_unattended

PREFIX = re.compile(r'^mcp__(?:outline|plugin_worklog-persist_outline)__(.+)$')
SESSION = re.compile(r'[A-Za-z0-9_-]{1,128}')
DENIAL = re.compile(r'permission|forbidden|access denied|not authorized|user (?:denied|declined)|\b403\b', re.I)


def state_home():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'worklog-persist'


def eligible_store(cwd, ident=None):
    identity = ident or daily_status.identity(cwd)
    if identity['ignored'] or identity['config_error'] or not identity['tasks_path']:
        return None
    scope = [identity['repo_root'], identity['world'], identity['tasks_path']]
    return CheckpointStore(json.dumps(scope, ensure_ascii=False))


def daily_note(daily, project, entry, session):
    """Queue a delivered checkpoint for the world's daily status. Returns a cue when a refresh is due."""
    item = daily_status.item_from_checkpoint(project, entry) if daily and entry.get('url') else None
    if item is None or daily_status._valid_item(item):
        return None
    try:
        daily.add(item)
        return daily_status.cue(daily.due(time.time(), session))
    except (OSError, daily_status.DailyStatusError) as exc:
        # The checkpoint is already confirmed; a broken daily queue must not hide that.
        return f'Daily status not queued: {exc}. Task work and its record are unaffected.'


def daily_fetch(daily, data):
    """Confirm daily items held by a fetched daily document. Never raises into the hook."""
    doc = fetched(data)
    if not daily or not doc:
        return None
    try:
        done = daily.observe(doc['id'], doc['title'], doc['text'], time.time())
    except (OSError, daily_status.DailyStatusError) as exc:
        return f'Daily status not confirmed: {exc}.'
    if not done:
        return None
    left = daily.pending(doc['title'].strip())
    if left:
        return f'Daily status partly confirmed ({len(done)} rows); {len(left)} rows still pending. Re-render and patch only those.'
    return 'Daily status confirmed. No further daily write is needed until the next cue.'


def fetched(data, *, require_complete=False):
    args = data['tool_input']
    if args.get('resource') != 'document' or not args.get('id'):
        return None
    response = data.get('tool_response')
    if isinstance(response, dict):
        if response.get('isError') or response.get('is_error'):
            return None
        response = response.get('content')
    # DSH flattens MCP text blocks into one string. Parse only the leading
    # metadata object; never search the body for something resembling a receipt.
    if isinstance(response, str):
        try:
            meta, end = json.JSONDecoder().raw_decode(response.lstrip())
        except ValueError:
            return None
        tail = response.lstrip()[end:]
        response = [{'type': 'text', 'text': json.dumps(meta)}]
        if tail.startswith('\n'):
            response.append({'type': 'text', 'text': tail.lstrip('\n')})
        elif tail.strip():
            return None
    decoded = decode_outline_result(response)
    if decoded:
        payload, blocks = decoded
        meta = payload.get('document')
        if payload.get('error') or payload.get('isError') or not isinstance(meta, dict):
            return None
        # A page may omit a conflicting section or another Checkpoints heading.
        if require_complete and (args.get('offset', 0) != 0 or payload.get('nextOffset') is not None
                                 or meta.get('nextOffset') is not None):
            return None
        body = '\n'.join(blocks) if blocks else meta.get('text')
        # Outline sends an explicit null parent for documents at the collection root.
        if (meta.get('id') == args['id'] and isinstance(body, str)
                and all(isinstance(meta.get(k), str) for k in ('title', 'url'))
                and 'parentDocumentId' in meta and isinstance(meta['parentDocumentId'], str | None)):
            return {**meta, 'text': body}
    return None


def cue_mark(store, session):
    key = hashlib.sha256(json.dumps([store.scope, session], ensure_ascii=False).encode()).hexdigest()
    return state_home() / 'checkpoints' / f'cue-{key}'


def cue_once(store, session, record, entries, message):
    """Repeat the pending cue only when the pending state changed since this session last saw it."""
    head = entries[0]
    state = json.dumps([record, len(entries), head['title'], head['child'], head['record_confirmed']])
    mark = cue_mark(store, session)
    try:
        if mark.read_text() == state:
            return None
    except FileNotFoundError:
        pass
    tmp = mark.with_name(f'{mark.name}.{os.getpid()}')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as fh:
        fh.write(state)
    os.replace(tmp, mark)
    return message


def context(event, message):
    return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': message}}


def checkpoint_write(action, args, entry):
    if action == 'create_document':
        return args.get('parentDocumentId') == entry['record'] and args.get('title') == entry['title']
    index_id = entry['index']['id'] if entry['index'] else None
    return action == 'update_document' and bool(args.get('id')) and args['id'] in (entry['record'], entry['child'], index_id)


def deny(reason):
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def write_error(event, data):
    if event == 'PostToolUseFailure':
        return str(data.get('error', ''))
    response = data.get('tool_response')
    if isinstance(response, dict) and (response.get('isError') or response.get('is_error') or response.get('error')):
        return str(response)
    return None


def run_hook(data):
    event = data.get('hook_event_name')
    session = data.get('session_id', '')
    if not isinstance(session, str) or not SESSION.fullmatch(session) or data.get('agent_id'):
        return None
    has_outbox = (state_home() / 'checkpoints').is_dir()
    has_daily = (state_home() / daily_status.STORE_DIR).is_dir()
    if event != 'SessionStart' and not (has_outbox or has_daily):
        return None
    ident = daily_status.identity(data.get('cwd') or os.getcwd())
    store = eligible_store(None, ident)
    if store is None:
        return None
    daily = daily_status.store_for(ident)
    if event == 'SessionStart':
        # Startup, /clear and compaction drop earlier cues from context.
        cue_mark(store, session).unlink(missing_ok=True)
        notice = (f'For resumable work only, after resolving the existing task record, run '
                  f'bash "${{CLAUDE_PLUGIN_ROOT}}/scripts/checkpoint.sh" watch {session} RECORD_ID. '
                  'On material results use the checkpoint protocol without waiting for a save request.')
        if has_outbox and store.entries():
            notice += ' This project has pending checkpoints. On resuming the matching task, inspect pending before another write.'
        if has_daily and daily:
            # Catch-up: a day left pending by an earlier session is written under its own date.
            cue = daily_status.cue(daily.due(time.time(), session))
            if cue:
                notice += ' ' + cue
        return context(event, notice)
    tool = data.get('tool_name', '')
    match = PREFIX.fullmatch(tool)
    action = match.group(1) if match else None
    args = data.get('tool_input') or {}
    if event == 'PostToolUse' and action == 'fetch' and has_daily:
        message = daily_fetch(daily, data)
        if message:
            return context(event, message)
    if not has_outbox:
        return None
    record = store.bound(session)
    if not record:
        return None
    entries = store.entries(record)
    entry = entries[0] if entries else None
    if event == 'PreToolUse':
        if not entry or not any(checkpoint_write(action, args, e) for e in entries):
            return None
        if entry['held']:
            return deny('Checkpoint on hold. Ask for permission to resume the denied write; do not use another writer.')
        if action == 'create_document':
            if entry['child'] or args.get('title') != entry['title'] or args.get('text') != entry['body']:
                return deny('Use only the oldest pending redacted body; do not recreate confirmed history.')
        elif args.get('id') == record:
            if not entry['child'] or entry['record_confirmed']:
                return deny('Record patches follow confirmed history. Do not repeat a confirmed record update.')
        elif not entry['record_confirmed'] or not entry['index'] or args.get('id') != entry['index']['id']:
            return deny('Fetch the existing child by ID; patch the Tasks index only after the record is confirmed.')
        return None  # Never grant permission on the user's behalf.
    error = write_error(event, data)
    if error is not None and entry and checkpoint_write(action, args, entry):
        if data.get('is_interrupt') or DENIAL.search(error):
            store.hold(record, True)
            target = args.get('id') or args.get('parentDocumentId')
            return context(event, f'Checkpoint pending. Ask whether the denied {action} on {target} may proceed. No retry or alternate writer until permitted.')
        return context(event, 'Checkpoint pending. Work outcome is unchanged. Reconcile by reading first when the service recovers; do not replay the write blindly.')
    if event == 'PostToolUse' and action == 'fetch' and entry:
        doc = fetched(data, require_complete=True)
        index_id = entry['index']['id'] if entry['index'] else None
        if doc and (doc['id'] in (record, index_id) or doc['parentDocumentId'] == record):
            notice = store.observe(doc)
            after = store.entries(record)
            if not after or after[0]['title'] != entry['title']:
                message = notice or 'Staged checkpoint confirmed in history, task record and any staged Tasks index row.'
                cue = daily_note(daily, ident['project'], entry, session)
                return context(event, f'{message} {cue}' if cue else message)
            if notice:
                return context(event, notice)
            if after[0]['record_confirmed']:
                return context(event, 'History and record confirmed. Resume only the pending Tasks index row, then fetch its parent by ID.')
            if not entry['child'] and after[0]['child']:
                return context(event, 'History confirmed. Resume only the record patches and fetch the record by ID.')
    if entry:
        if entry['held']:
            return None
        if action in ('create_document', 'update_document'):
            return context(event, 'Delivery is still pending. Fetch the document by ID; a write receipt alone is not confirmation.')
        message = cue_once(store, session, record, entries, 'Checkpoint pending. Inspect pending and resume only the missing step once its blocker clears; do not retry on a timer.')
        return context(event, message) if message else None
    cue_mark(store, session).unlink(missing_ok=True)
    if not action and event in ('PostToolUse', 'PostToolUseFailure'):
        if tool == 'Bash' and args.get('run_in_background'):
            return context(event, 'Checkpoint only the request state if material; background dispatch is not completion. Follow up on the later result.')
        return context(event, 'If this result changes the task, checkpoint now: decision and reason, outcome and evidence, or blocker. Name unverified criteria. Skip routine results.')
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('verb', choices=('hook', 'watch', 'leave', 'stage', 'pending', 'hold', 'resume'))
    parser.add_argument('session', nargs='?')
    parser.add_argument('record', nargs='?')
    args = parser.parse_args()
    disabled = (os.environ.get('WORKLOG_HOOK_OFF') == '1' or (state_home() / 'off').exists() or is_unattended())
    if args.verb == 'hook':
        if not disabled:
            output = run_hook(json.load(sys.stdin))
            if output:
                print(json.dumps(output))
        return
    if disabled or not SESSION.fullmatch(args.session or ''):
        parser.error('checkpoint tracking is off, unattended or missing the hook session ID')
    store = eligible_store(os.getcwd())
    if store is None:
        parser.error('cannot track an ignored or unresolved task; check the resolver')
    if args.verb in ('watch', 'leave'):
        if args.verb == 'watch' and not args.record:
            parser.error('watch needs the resolved task record ID')
        store.bind(args.session, args.record if args.verb == 'watch' else None)
        print(json.dumps({'watching': store.bound(args.session)}))
        return
    record = store.bound(args.session)
    if not record:
        parser.error('watch the resolved task record first')
    if args.verb == 'stage':
        intent = json.load(sys.stdin)
        result = store.stage(record, intent['title'], intent['body'], intent['sections'], index=intent.get('index'))
    elif args.verb == 'pending':
        result = store.entries(record)
    else:
        result = store.hold(record, args.verb == 'hold')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, LookupError, CheckpointStoreError, daily_status.DailyStatusError,
            subprocess.SubprocessError) as exc:
        sys.exit(f'Worklog checkpoint not confirmed: {exc}')
