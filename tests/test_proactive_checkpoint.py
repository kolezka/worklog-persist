"""Drive registered command hooks in fresh processes. The writer stands in for the agent;
only the hook can see a fetch and advance the pending checkpoint. No live restart or MCP.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'scripts/checkpoint.sh'
SESSION = 'fixture-session'
RECORD = '7d9628a4-2cdb-47ae-ba31-8a564438bdb8'
TITLE = '2026-11-30 restart verified'
ACCEPTED = 'Restart accepted and deferred. Completion not yet verified.'
VERIFIED = 'Restart confirmed: new process 42 responds. RPC reports configuration B. E2E niezweryfikowane.'
LINK = 'https://example.test/doc/history'


@pytest.fixture
def env(tmp_path):
    config = tmp_path / 'config.yaml'
    config.write_text('worlds: []\n')
    # Do not expose the calling session's credentials in pytest's fixture diagnostics.
    return {'HOME': os.environ['HOME'], 'UV_OFFLINE': '1', 'WORKLOG_CONFIG': str(config), 'WORKLOG_WORLD': 'Fixture',
            'XDG_STATE_HOME': str(tmp_path / 'state'), 'CLAUDE_PLUGIN_ROOT': str(ROOT),
            'PATH': f'{Path(sys.executable).parent}:{os.environ["PATH"]}',
            'CLAUDE_CODE_SESSION_ATTENDED': '1', 'WORKLOG_HOOK_OFF': '0'}


def fire(env, event, tool='', args=None, response=None, session=SESSION, **extra):
    config = json.loads((ROOT / 'hooks/hooks.json').read_text())['hooks']
    messages = []
    for group in config.get(event, []):
        matcher = group.get('matcher', '*')
        if matcher != '*' and not re.search(matcher, tool or 'startup'):
            continue
        payload = dict(hook_event_name=event, session_id=session, cwd=str(ROOT),
                       tool_name=tool, tool_input=args or {}, tool_response=response, **extra)
        for hook in group['hooks']:
            result = subprocess.run(['bash', '-c', hook['command']], input=json.dumps(payload),
                                    cwd=ROOT, env=env, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            if result.stdout.strip():
                messages.append(json.loads(result.stdout)['hookSpecificOutput'])
    return messages


def cli(env, verb, *args, data=None, session=SESSION):
    r = subprocess.run(['bash', str(HELPER), verb, session, *args], cwd=ROOT,
                       input=json.dumps(data), env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def cue(messages):
    return ' '.join(m.get('additionalContext', '') for m in messages)


def fetch(env, docid, doc, session=SESSION):
    meta = {k: v for k, v in doc.items() if k != 'text'}
    blocks = [{'type': 'text', 'text': json.dumps({'document': meta})},
              {'type': 'text', 'text': doc['text']}]
    return fire(env, 'PostToolUse', 'mcp__outline__fetch', {'resource': 'document', 'id': docid},
                {'content': blocks, 'isError': False}, session=session)


def test_deferred_restart_recovers_without_a_save_prompt(env):
    status = {'id': RECORD, 'title': 'restart', 'parentDocumentId': 'tasks',
              'url': 'https://example.test/doc/restart', 'text': '## Verified facts\n\nAwaiting dispatch.'}
    child_docs = []
    enrolled = 'checkpoint.sh" watch' in cue(fire(env, 'SessionStart'))
    if enrolled:
        cli(env, 'watch', RECORD)
    dispatch = cue(fire(env, 'PostToolUse', 'Bash', {'run_in_background': True}, {'backgroundTaskId': 'later'}))
    if dispatch:
        assert 'not completion' in dispatch
        accepted = cli(env, 'stage', data={'title': '2026-11-30 restart deferred',
                       'body': ACCEPTED, 'sections': {'Verified facts': ACCEPTED}})
        notice = {'id': 'dispatch', 'parentDocumentId': RECORD, 'title': accepted['title'],
                  'text': accepted['body'], 'url': 'https://example.test/doc/dispatch'}
        child_docs.append(notice)
        fetch(env, 'dispatch', notice)
        status['text'] = f"## Verified facts\n\n{ACCEPTED}\n\n## Checkpoints\n\n* [dispatch]({notice['url']})"
        fetch(env, RECORD, status)
        assert not cli(env, 'pending')
    assert 'Restart confirmed' not in status['text']
    result = cue(fire(env, 'PostToolUse', 'mcp__fixture__rpc', {}, {'pid': 42, 'config': 'B'}))
    assert 'checkpoint' in result.lower(), 'no mid-turn checkpoint cue after the RPC result'
    intent = {'title': TITLE, 'body': VERIFIED + '\n\nRecord: [restart](' + status['url'] + ')',
              'sections': {'Verified facts': VERIFIED}}
    cli(env, 'stage', data=intent)
    create = {'parentDocumentId': RECORD, 'title': TITLE, 'text': intent['body']}
    fire(env, 'PostToolUseFailure', 'mcp__outline__create_document', create, error='temporarily unavailable')
    assert cli(env, 'pending')[0]['child'] is None
    # A later tool result, not a user request, wakes recovery. The stub writer uses
    # the stored intent rather than reconstructing the RPC evidence from its session.
    assert 'pending' in cue(fire(env, 'PostToolUse', 'Bash', {'command': 'status'}, {'stdout': 'online'})).lower()
    entry, = cli(env, 'pending')
    child = {'id': 'history', 'url': LINK, 'parentDocumentId': entry['record'],
             'title': entry['title'], 'text': entry['body']}
    child_docs.append(child)
    fetch(env, 'history', child)
    assert cli(env, 'pending')[0]['child'] == 'history'
    fire(env, 'PostToolUseFailure', 'mcp__outline__update_document', {'id': RECORD}, error='connection closed')
    # New session. The child already exists: even a repeat create is refused.
    session = 'resumed'
    assert 'pending' in cue(fire(env, 'SessionStart', session=session)).lower()
    cli(env, 'watch', RECORD, session=session)
    decision, = fire(env, 'PreToolUse', 'mcp__outline__create_document', create, session=session)
    assert decision['permissionDecision'] == 'deny'
    entry, = cli(env, 'pending', session=session)
    assert entry['child'] == 'history'
    status['text'] = status['text'].replace(ACCEPTED, entry['sections']['Verified facts']) + '\n* [' + TITLE + '](' + entry['url'] + ')'
    fetch(env, 'wrong-request-id', status, session=session)
    assert cli(env, 'pending', session=session), 'wrong fetch must not acknowledge the record'
    fetch(env, RECORD, status, session=session)
    assert cli(env, 'pending', session=session) == []
    assert [doc['text'] for doc in child_docs] == [ACCEPTED, intent['body']]
    assert status['text'].count(LINK) == 1
    assert VERIFIED in status['text']


HOME_PATH = 'Script: ~/upgrade-1113/upgrade.sh'
OUTLINE_PATH = r'Script: \~/upgrade-1113/upgrade.sh'


def test_fetched_preserves_identity_and_escaped_markdown(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    from checkpoint import fetched

    meta = {'id': 'child', 'title': TITLE, 'url': LINK, 'parentDocumentId': RECORD}
    metadata = json.dumps({'document': meta})
    blocks = [{'type': 'text', 'text': metadata}, {'type': 'text', 'text': OUTLINE_PATH}]
    for response in (blocks, {'content': blocks, 'isError': False}, metadata + '\n' + OUTLINE_PATH):
        data = {'tool_input': {'resource': 'document', 'id': 'child'}, 'tool_response': response}
        assert fetched(data) == {**meta, 'text': OUTLINE_PATH}


@pytest.mark.parametrize('readback', [HOME_PATH, OUTLINE_PATH], ids=['literal-control', 'outline-escape'])
def test_home_path_readback_through_hook(env, readback):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': HOME_PATH, 'sections': {}})
    fetch(env, 'history', {'id': 'history', 'parentDocumentId': RECORD, 'title': TITLE,
                           'url': LINK, 'text': readback})
    assert cli(env, 'pending')[0]['child'] == 'history'


@pytest.mark.parametrize(('sent', 'observed'), [
    (HOME_PATH, OUTLINE_PATH.replace('1113', '1114')),
    ('Script: ~/dir/file', r'Script: \\~/dir/file'),
    ('Script: dir/~/file', r'Script: dir/\~/file'),
    ('[script](~/file)', r'[script](\~/file)'),
    ('[script]: ~/file', r'[script]: \~/file'),
    ('`run ~/file`', r'`run \~/file`'),
    ('``run `\nScript: ~/file\n` now``', '``run `\nScript: \\~/file\n` now``'),
    ('````sh\n```\n\nScript: ~/file\n````', '````sh\n```\n\nScript: \\~/file\n````'),
    ('    Script: ~/file', r'    Script: \~/file'),
])
def test_different_child_body_stays_pending_with_private_reason(env, sent, observed):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': sent, 'sections': {}})
    message = cue(fetch(env, 'history', {'id': 'history', 'parentDocumentId': RECORD, 'title': TITLE,
                                         'url': LINK, 'text': observed}))
    assert cli(env, 'pending')[0]['child'] is None
    assert 'body differs' in message.lower()
    assert 'file' not in message and 'upgrade' not in message


def test_child_fetch_requires_identity_and_success(env):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': HOME_PATH, 'sections': {}})
    doc = {'id': 'history', 'url': LINK, 'parentDocumentId': RECORD, 'title': TITLE, 'text': HOME_PATH}
    create = {'title': TITLE, 'parentDocumentId': RECORD, 'text': HOME_PATH}
    fire(env, 'PostToolUse', 'mcp__outline__create_document', create, {'success': True, 'document': doc})
    assert cli(env, 'pending')[0]['child'] is None
    for requested, returned in [('wrong-id', doc), ('history', {**doc, 'parentDocumentId': 'other'}),
                                ('history', {**doc, 'title': 'other'})]:
        fetch(env, requested, returned)
        assert cli(env, 'pending')[0]['child'] is None
    blocks = [{'type': 'text', 'text': json.dumps({'document': doc})}]
    for response in [{'isError': True, 'content': blocks}, {'content': [{'type': 'text', 'text': 'not metadata'}]}]:
        fire(env, 'PostToolUse', 'mcp__outline__fetch', {'resource': 'document', 'id': 'history'}, response)
        assert cli(env, 'pending')[0]['child'] is None
    fetch(env, 'history', doc)
    assert cli(env, 'pending')[0]['child'] == 'history'


def test_collection_root_record_confirms_only_matching_checkpoint(env):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': VERIFIED, 'sections': {'Status': 'active'}})
    cli(env, 'stage', data={'title': '2026-11-30 next step', 'body': ACCEPTED, 'sections': {}})
    child = {'id': 'history', 'url': LINK, 'title': TITLE, 'text': VERIFIED}
    fetch(env, 'history', {**child, 'parentDocumentId': None})
    assert cli(env, 'pending')[0]['child'] is None
    fetch(env, 'history', {**child, 'parentDocumentId': RECORD})
    first, second = cli(env, 'pending')
    assert first['child'] == 'history'

    record = {'id': RECORD, 'title': 'restart', 'url': 'https://example.test/doc/restart',
              'text': f'## Status\n\nactive\n\n## Checkpoints\n\n* [restart]({LINK})'}
    for invalid in (record, {**record, 'parentDocumentId': False},
                    {**record, 'parentDocumentId': None, 'text': record['text'].replace('active', 'stale')}):
        fetch(env, RECORD, invalid)
        assert cli(env, 'pending') == [first, second]
    fetch(env, RECORD, {**record, 'parentDocumentId': None})
    assert cli(env, 'pending') == [second]


def test_superseded_history_drains_one_at_a_time_without_reverting_the_record(env):
    cli(env, 'watch', RECORD)
    sections = [
        {'Objective': 'first', 'Verified facts': 'old', 'Blockers': 'unchanged'},
        {'Verified facts': 'draft'},
        {'Objective': 'current', 'Next action': 'check', 'Verified facts': 'merged'},
        {'Verified facts': 'checked'},
        {'Decisions': 'retain history', 'Verified facts': 'current'},
    ]
    intents = [dict(title=f'2026-11-30 step {i}', body=f'Step {i} history.\n\nRecord: [task](https://example.test/doc/task)',
                    sections=patch) for i, patch in enumerate(sections)]
    for intent in intents:
        cli(env, 'stage', data=intent)
    current = ('## Objective\n\ncurrent\n\n## Verified facts\n\ncurrent\n\n## Blockers\n\nunchanged\n\n'
               '## Next action\n\ncheck\n\n## Decisions\n\nretain history\n\n## Checkpoints\n\n')
    record = dict(id=RECORD, title='task', parentDocumentId=None, url='https://example.test/doc/task')
    links = []
    for i, intent in enumerate(intents):
        url = f'{LINK}-{i}'
        child = dict(id=f'cp-{i}', parentDocumentId=RECORD, title=intent['title'], url=url, text=intent['body'])
        # The first history link predates recovery. The others still need to be added.
        link = f"* [{intent['title']}]({url})"
        if i == 0:
            links.insert(0, link)
            fetch(env, RECORD, dict(record, text=current + link))
            assert len(cli(env, 'pending')) == 5
        fetch(env, child['id'], child)
        if i:
            message = cue(fetch(env, RECORD, dict(record, text=current + '\n'.join(links))))
            assert len(cli(env, 'pending')) == len(intents) - i
            if i < 4:
                assert 'link only' in message.lower()
            links.insert(0, link)
        live = dict(record, text=current + '\n'.join(links))
        message = cue(fetch(env, RECORD, live))
        assert [e['title'] for e in cli(env, 'pending')] == [e['title'] for e in intents[i + 1:]]
        if i < 4:
            assert 'superseded' in message.lower() and 'Staged checkpoint confirmed' not in message
        else:
            assert 'Staged checkpoint confirmed' in message
        if i == 0:
            assert 'Daily status' in message
        assert cli(env, 'stage', data=intent) is None
        fetch(env, RECORD, live)
        assert len(cli(env, 'pending')) == len(intents) - i - 1


def test_supersession_needs_one_complete_record_fetch(env):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': VERIFIED, 'sections': {'Verified facts': 'old'}})
    cli(env, 'stage', data={'title': '2026-11-30 later', 'body': ACCEPTED, 'sections': {'Verified facts': 'new'}})
    fetch(env, 'history', dict(id='history', url=LINK, title=TITLE, text=VERIFIED, parentDocumentId=RECORD))
    record = dict(id=RECORD, title='task', parentDocumentId=None, url='https://example.test/doc/task',
                  text=f'## Verified facts\n\nnew\n\n## Checkpoints\n\n* [history]({LINK})')
    args = {'resource': 'document', 'id': RECORD}
    for request, payload in [(args, {'document': record, 'nextOffset': 100}),
                             (dict(args, offset=100), {'document': record})]:
        fire(env, 'PostToolUse', 'mcp__outline__fetch', request, [{'type': 'text', 'text': json.dumps(payload)}])
        assert len(cli(env, 'pending')) == 2
    fetch(env, RECORD, record)
    assert len(cli(env, 'pending')) == 1


def test_resume_existing_child_then_drain_four_in_order(env):
    cli(env, 'watch', RECORD)
    intents = [{'title': f'2026-11-30 step {i}', 'body': HOME_PATH if i == 0 else f'Step {i}',
                'sections': {'Status': f'Step {i}'}} for i in range(4)]
    for intent in intents:
        cli(env, 'stage', data=intent)
    existing = {'id': 'child-0', 'url': LINK + '-0', 'title': intents[0]['title'],
                'parentDocumentId': RECORD, 'text': OUTLINE_PATH}
    session = 'resumed'
    cli(env, 'watch', RECORD, session=session)
    record = {'id': RECORD, 'title': 'task', 'url': 'https://example.test/doc/task', 'parentDocumentId': 'tasks'}
    links = []
    for i, intent in enumerate(intents):
        remaining = cli(env, 'pending', session=session)
        assert [e['title'] for e in remaining] == [it['title'] for it in intents[i:]]
        assert all(e['child'] is None for e in remaining)
        create = {'title': intent['title'], 'parentDocumentId': RECORD, 'text': intent['body']}
        if i == 0:
            child = existing  # Reconcile the existing ID without replaying the create.
        else:
            assert not fire(env, 'PreToolUse', 'mcp__outline__create_document', create, session=session)
            child = {**create, 'id': f'child-{i}', 'url': f'{LINK}-{i}'}
            fire(env, 'PostToolUse', 'mcp__outline__create_document', create, {'success': True}, session=session)
        fetch(env, child['id'], child, session=session)
        head = cli(env, 'pending', session=session)[0]
        assert (head['child'], head['url']) == (child['id'], child['url'])
        decision, = fire(env, 'PreToolUse', 'mcp__outline__create_document', create, session=session)
        assert decision['permissionDecision'] == 'deny'
        links.append(f"- [{child['title']}]({child['url']})")
        record['text'] = f'## Status\n\nStep {i}\n\n## Checkpoints\n\n' + '\n'.join(links)
        fetch(env, RECORD, record, session=session)
    assert cli(env, 'pending', session=session) == []


def test_declined_write_is_held_across_sessions_until_reauthorized(env):
    cli(env, 'watch', RECORD)
    intent = {'title': TITLE, 'body': VERIFIED, 'sections': {'Status': 'active'}}
    cli(env, 'stage', data=intent)
    create = {'parentDocumentId': RECORD, 'title': TITLE, 'text': VERIFIED}
    tool = 'mcp__outline__create_document'
    # MCP returned its error as a tool result, not a failed host invocation.
    msg = cue(fire(env, 'PostToolUse', tool, create, {'isError': True, 'content': [
        {'type': 'text', 'text': '403: access denied'}]}))
    assert 'ask' in msg.lower() and 'create_document' in msg and RECORD in msg
    cli(env, 'watch', RECORD, session='after-denial')
    assert cli(env, 'pending', session='after-denial')[0]['held']
    blocked, = fire(env, 'PreToolUse', tool, create, session='after-denial')
    assert blocked['permissionDecision'] == 'deny'
    cli(env, 'resume', session='after-denial')
    assert not fire(env, 'PreToolUse', tool, create, session='after-denial')


@pytest.mark.parametrize('index_parent', ['project', None], ids=['nested', 'collection-root'])
def test_status_change_resumes_only_the_index(env, index_parent):
    cli(env, 'watch', RECORD)
    row = '* **[restart](/doc/restart)** (doing, 2026-11-30): RPC verified.'
    cli(env, 'stage', data={'title': TITLE, 'body': VERIFIED, 'sections': {'Status': 'active'},
                            'index': {'id': 'tasks', 'line': row}})
    fetch(env, 'history', {'id': 'history', 'url': LINK, 'title': TITLE, 'text': VERIFIED, 'parentDocumentId': RECORD})
    record = {'id': RECORD, 'url': 'https://example.test/doc/restart', 'title': 'restart', 'parentDocumentId': 'tasks',
              'text': f'## Status\n\nactive\n\n## Checkpoints\n\n* [restart]({LINK})'}
    fetch(env, RECORD, {**record, 'parentDocumentId': None})
    assert not cli(env, 'pending')[0]['record_confirmed']
    fetch(env, RECORD, record)
    assert cli(env, 'pending')[0]['record_confirmed']
    tool = 'mcp__outline__update_document'
    assert fire(env, 'PreToolUse', tool, {'id': RECORD})[0]['permissionDecision'] == 'deny'
    assert not fire(env, 'PreToolUse', tool, {'id': 'tasks'})
    fire(env, 'PostToolUseFailure', tool, {'id': 'tasks'}, error='connection reset')
    index = {'id': 'tasks', 'url': 'https://example.test/doc/tasks', 'title': 'Tasks', 'parentDocumentId': index_parent}
    fetch(env, 'tasks', {**index, 'text': row.replace('doing', 'blocked')})
    assert cli(env, 'pending')[0]['record_confirmed']
    # Outline renders **[slug](url)** as [**slug**](url) on read-back.
    fetch(env, 'tasks', {**index, 'text': row.replace('**[restart](/doc/restart)**', '[**restart**](/doc/restart)')})
    assert not cli(env, 'pending')


def test_hook_starts_with_uv_when_direct_script_execution_is_disabled(env, tmp_path):
    shim = tmp_path / 'python3'
    shim.write_text('#!/bin/sh\nif [ "$1" = - ]; then exec ' + sys.executable + ' "$@"; fi\nexit 1\n')
    shim.chmod(0o700)
    env['PATH'] = f'{tmp_path}:{env["PATH"]}'
    assert 'watch' in cue(fire(env, 'SessionStart'))


def test_unwatched_off_and_unattended_have_no_result_hooks(env):
    cli(env, 'watch', RECORD)
    for environ, session in [(env, 'trivial'), ({**env, 'WORKLOG_HOOK_OFF': '1'}, SESSION),
                             ({**env, 'CLAUDE_CODE_SESSION_ATTENDED': '0'}, SESSION)]:
        assert not fire(environ, 'PostToolUse', 'mcp__fixture__rpc', response={'pid': 42}, session=session)
    cli(env, 'leave')
    assert not fire(env, 'PostToolUse', 'Bash', response={'stdout': 'ok'})


def test_pending_cue_repeats_only_after_its_state_changes(env):
    # Ordinary tool results must not re-send the same pending cue on every call.
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': VERIFIED, 'sections': {'Verified facts': VERIFIED}})

    def bash():
        return cue(fire(env, 'PostToolUse', 'Bash', {'command': 'ls'}, {'stdout': ''}))

    assert 'Checkpoint pending' in bash()
    assert bash() == '' and bash() == ''
    # A confirmed child changes the entry state, so the remaining step is cued once.
    entry, = cli(env, 'pending')
    fetch(env, 'history', {'id': 'history', 'url': LINK, 'parentDocumentId': RECORD,
                           'title': entry['title'], 'text': entry['body']})
    assert cli(env, 'pending')[0]['child'] == 'history'
    assert 'Checkpoint pending' in bash()
    assert bash() == ''
    # Another session has its own context and gets its own first cue.
    cli(env, 'watch', RECORD, session='other')
    assert 'Checkpoint pending' in cue(fire(env, 'PostToolUse', 'Bash', {'command': 'ls'}, {}, session='other'))
    # Compaction or /clear drops the earlier cue from context, so it comes back once.
    fire(env, 'SessionStart', source='compact')
    assert 'Checkpoint pending' in bash()
    assert bash() == ''


LIST_BODY = '## Verification\n\n- bun test: 4280 pass\n- SIL_*_DIR in /tmp'
OUTLINE_LIST_BODY = '## Verification\n\n* bun test: 4280 pass\n* SIL_\\*_DIR in /tmp'


@pytest.mark.parametrize('readback', [LIST_BODY, OUTLINE_LIST_BODY], ids=['literal-control', 'outline-lists'])
def test_list_marker_readback_through_hook(env, readback):
    cli(env, 'watch', RECORD)
    cli(env, 'stage', data={'title': TITLE, 'body': LIST_BODY, 'sections': {}})
    fetch(env, 'history', {'id': 'history', 'parentDocumentId': RECORD, 'title': TITLE,
                           'url': LINK, 'text': readback})
    assert cli(env, 'pending')[0]['child'] == 'history'
