"""Daily world status: one document per world and date, refreshed at most once per interval.
Unit tests drive the queue directly; the last tests drive the registered hooks in fresh processes.
"""
import json

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))

import daily_status  # noqa: E402
from daily_status import DailyStore, render, confirmed  # noqa: E402
from test_proactive_checkpoint import cli, cue, env, fetch, fire  # noqa: E402,F401

DAY = '2026-12-15'
T0 = 1_000_000.0
DOC = '5b0f6a52-1c2d-4e3f-8a9b-0c1d2e3f4a5b'


def item(task='alpha', title=f'{DAY} first step', project='proj', status='active', n=1, date=DAY):
    return {'date': date, 'project': project, 'task': task,
            'record_url': f'https://example.test/doc/{task}-rec', 'title': title,
            'url': f'https://example.test/doc/{task}-cp{n}', 'status': status}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.delenv('WORKLOG_DAILY_INTERVAL_MIN', raising=False)
    return DailyStore('World', 'World/status-reports')


def apply(body, ops):
    """Stand in for Outline: apply planned operations the way update_document does."""
    for op in ops:
        if op['op'] in ('create', 'replace'):
            body = op['text']
        elif op['op'] == 'append':
            body += op['text']
        else:
            assert body.count(op['findText']) == 1, op
            body = body.replace(op['findText'], op['text'])
    return body


def refresh(store, body, now, session='s1'):
    plan = store.begin(session, now)
    if not plan['due']:
        return body, plan
    ops = render(body, store.world, DAY, store.pending(DAY))
    body = apply(body, ops)
    store.bind(DAY, DOC)
    store.observe(DOC, DAY, body, now)
    return body, plan


def test_first_change_of_a_day_is_due_at_once(store):
    assert not store.due(T0)['due']
    store.add(item())
    plan = store.due(T0)
    assert plan['due'] and plan['reason'] == 'first update for a date'
    ops = render('', 'World', DAY, store.pending(DAY))
    assert [o['op'] for o in ops] == ['create'] and ops[0]['title'] == DAY
    assert '## proj' in ops[0]['text'] and '[alpha](https://example.test/doc/alpha-rec)' in ops[0]['text']


def test_later_changes_wait_for_the_interval(store):
    # Acceptance example 1: 09:10 creates, 09:20 and 09:45 wait, 10:10 writes both.
    store.add(item(n=1))
    body, plan = refresh(store, '', T0)
    assert plan['due'] and not store.pending(DAY)
    store.add(item(n=2, title=f'{DAY} second'))
    body, plan = refresh(store, body, T0 + 10 * 60)
    assert not plan['due'] and plan['reason'] == 'refreshed recently'
    store.add(item(task='beta', project='other', title=f'{DAY} beta'))
    assert not store.due(T0 + 35 * 60)['due']
    body, plan = refresh(store, body, T0 + 60 * 60)
    assert plan['due'] and plan['reason'] == 'interval elapsed'
    assert not store.pending(DAY)
    assert body.count('## proj') == 1 and '## other' in body
    assert 'alpha-cp1' in body and 'alpha-cp2' in body and 'beta-cp1' in body
    assert body.count('alpha-rec') == 1, 'one row per task, updated in place'


def test_patch_leaves_hand_written_text_untouched(store):
    body = f'Intro by hand.\n\n## proj\n\n{render("", "World", DAY, [item()])[0]["text"].split(chr(10))[-1]}\n\nNote by hand.\n\n## Later\n\nMore.'
    ops = render(body, 'World', DAY, [item(), item(n=2, title=f'{DAY} next')])
    assert {o['op'] for o in ops} == {'patch'}
    after = apply(body, ops)
    for kept in ('Intro by hand.', 'Note by hand.', '## Later\n\nMore.'):
        assert kept in after
    assert 'alpha-cp2' in after and after.count('alpha-rec') == 1


def test_new_task_lands_under_its_project(store):
    body = apply('', render('', 'World', DAY, [item()]))
    body += '\n\n## Other notes\n\nKeep.'
    after = apply(body, render(body, 'World', DAY, [item(task='gamma')]))
    proj = after.index('## proj')
    assert proj < after.index('gamma-rec') < after.index('## Other notes')


def test_render_is_idempotent(store):
    items = [item(), item(task='beta')]
    body = apply('', render('', 'World', DAY, items))
    assert render(body, 'World', DAY, items) == []


def test_duplicate_heading_is_refused(store):
    body = '## proj\n\nA\n\n## proj\n\nB'
    with pytest.raises(ValueError, match='sections named'):
        render(body, 'World', DAY, [item()])


def test_ambiguous_anchor_falls_back_to_replace(store):
    body = '## proj\n\nsame\n\n## x\n\nsame'
    ops = render(body, 'World', DAY, [item()])
    assert [o['op'] for o in ops] == ['replace']
    assert apply(body, ops).count('same') == 2


def test_outline_rendering_still_confirms(store):
    body = apply('', render('', 'World', DAY, [item()]))
    # Outline returns `-` bullets and moves emphasis inside the link text.
    echoed = body.replace('* **[alpha](https://example.test/doc/alpha-rec)**', '- [**alpha**](https://example.test/doc/alpha-rec)')
    assert confirmed(echoed, [item()]) == [item()]


def test_replay_and_concurrent_sessions_do_not_duplicate(store):
    # Acceptance example 3: the same checkpoint queued twice and two sessions racing.
    assert store.add(item()) is True
    assert store.add(item()) is False
    assert store.begin('s1', T0)['due']
    second = store.begin('s2', T0 + 60)
    assert not second['due'] and 'another session' in second['reason']
    body, _ = refresh(store, '', T0 + 120, 's1')
    assert store.add(item()) is False, 'a delivered item is not queued again'
    assert body.count('alpha-cp1') == 1


def test_stale_claim_expires(store):
    store.add(item())
    store.begin('s1', T0)
    assert store.begin('s2', T0 + daily_status.CLAIM_SECONDS)['due']


def test_catch_up_keeps_the_original_date(store):
    # Acceptance example 2: a change on the 15th, refreshed on the 16th, lands in the 15th.
    store.add(item())
    body, plan = refresh(store, '', T0)
    store.add(item(n=2, title=f'{DAY} late evening'))
    next_day = T0 + 13 * 3600
    plan = store.begin('s9', next_day)
    assert plan['due'] and plan['dates'] == [DAY] and plan['docs'] == {DAY: DOC}
    after = apply(body, render(body, 'World', DAY, store.pending(DAY)))
    assert store.observe(DOC, DAY, after, next_day)
    assert 'alpha-cp2' in after


def test_wrong_document_confirms_nothing(store):
    store.add(item())
    body = apply('', render('', 'World', DAY, store.pending(DAY)))
    store.bind(DAY, DOC)
    assert store.observe('0' * 8 + DOC[8:], DAY, body, T0) == []
    assert store.observe(DOC, '2026-12-16', body, T0) == []
    assert store.observe(DOC, DAY, '## proj\n\nnothing', T0) == []
    assert store.pending(DAY)


def test_hold_blocks_until_resumed(store):
    store.add(item())
    store.hold(True)
    assert not store.due(T0)['due']
    store.hold(False)
    assert store.due(T0)['due']


def test_bind_refuses_a_second_document(store):
    store.bind(DAY, DOC)
    with pytest.raises(ValueError, match='already bound'):
        store.bind(DAY, '1' * 8 + DOC[8:])


def test_redacts_before_planning(store):
    secret = 'sk-ant-api03-' + 'A' * 40
    store.add(item(title=f'{DAY} leaked {secret}'))
    text = render('', 'World', DAY, store.pending(DAY))[0]['text']
    assert secret not in text


def test_interval_override(store, monkeypatch):
    monkeypatch.setenv('WORKLOG_DAILY_INTERVAL_MIN', '5')
    store.add(item())
    refresh(store, '', T0)
    store.add(item(n=2, title=f'{DAY} b'))
    assert store.due(T0 + 5 * 60)['due']
    monkeypatch.setenv('WORKLOG_DAILY_INTERVAL_MIN', 'soon')
    with pytest.raises(daily_status.DailyStatusError):
        store.due(T0)


def test_state_file_is_private(store, tmp_path):
    store.add(item())
    files = list((tmp_path / 'state/worklog-persist/daily').glob('*.json'))
    assert len(files) == 1 and oct(files[0].stat().st_mode & 0o777) == '0o600'


def test_item_needs_a_record_backlink():
    entry = {'title': f'{DAY} x', 'body': 'no link', 'url': 'https://example.test/doc/x', 'sections': {}}
    assert daily_status.item_from_checkpoint('p', entry) is None
    entry['body'] = 'Done.\n\nRecord: [alpha](https://example.test/doc/alpha-rec)'
    entry['sections'] = {'Status': 'blocked on review'}
    got = daily_status.item_from_checkpoint('p', entry)
    assert got['task'] == 'alpha' and got['status'] == 'blocked' and got['date'] == DAY


# Hook integration --------------------------------------------------------------

RECORD = '7d9628a4-2cdb-47ae-ba31-8a564438bdb8'
REC_URL = 'https://example.test/doc/alpha-rec'


def daily(env, verb, *args, data=None, session='fixture-session'):
    r = subprocess.run(['bash', str(ROOT / 'scripts/daily-status.sh'), verb, *([session] if session else []), *args],
                       cwd=ROOT, input=json.dumps(data), env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def deliver(env, title, child_id):
    cli(env, 'watch', RECORD)
    staged = cli(env, 'stage', data={'title': title, 'body': f'Done.\n\nRecord: [alpha]({REC_URL})',
                                     'sections': {'Status': 'active'}})
    child = {'id': child_id, 'parentDocumentId': RECORD, 'title': staged['title'], 'text': staged['body'],
             'url': f'https://example.test/doc/{child_id}'}
    fetch(env, child_id, child)
    record = {'id': RECORD, 'title': 'alpha', 'parentDocumentId': 'tasks', 'url': REC_URL,
              'text': f'## Status\n\nactive\n\n## Checkpoints\n\n* [{title}]({child["url"]})'}
    return cue(fetch(env, RECORD, record))


def test_hook_queues_a_delivered_checkpoint_and_confirms_the_daily_doc(env):
    message = deliver(env, f'{DAY} first', 'cp-one')
    assert 'Staged checkpoint confirmed' in message
    assert 'Daily status for world Fixture is due' in message
    plan = daily(env, 'begin')
    assert plan['due'] and plan['dates'] == [DAY]
    ops = daily(env, 'render', '--date', DAY, data={'body': ''}, session=None)
    assert ops[0]['op'] == 'create' and 'cp-one' in ops[0]['text']
    daily(env, 'bind', '--date', DAY, '--doc', DOC, session=None)
    doc = {'id': DOC, 'title': DAY, 'parentDocumentId': 'status', 'url': 'https://example.test/doc/day',
           'text': ops[0]['text']}
    assert 'Daily status confirmed' in cue(fetch(env, DOC, doc))
    assert not daily(env, 'due')['due']
    # A second delivery inside the hour stays queued without a cue.
    message = deliver(env, f'{DAY} second', 'cp-two')
    assert 'Staged checkpoint confirmed' in message and 'Daily status' not in message
    assert daily(env, 'due')['reason'] == 'refreshed recently'
    # The next session start repeats the cue only once the interval has elapsed.
    assert 'Daily status' not in cue(fire(env, 'SessionStart', session='later'))
    env = {**env, 'WORKLOG_DAILY_INTERVAL_MIN': '0'}
    assert 'Daily status for world Fixture is due' in cue(fire(env, 'SessionStart', session='later'))


def test_off_switch_blocks_the_daily_cli(env):
    r = subprocess.run(['bash', str(ROOT / 'scripts/daily-status.sh'), 'due'], cwd=ROOT,
                       env={**env, 'WORKLOG_HOOK_OFF': '1'}, capture_output=True, text=True)
    assert r.returncode != 0 and 'off or unattended' in r.stderr


def test_resolver_places_status_per_world(env):
    r = subprocess.run(['bash', str(ROOT / 'scripts/resolve-context.sh')], cwd=ROOT, env=env,
                       capture_output=True, text=True, check=True)
    ident = json.loads(r.stdout)
    # One document tree per world, beside the project folders, not inside one.
    assert ident['status_path'] == ident['kb_path'].rsplit('/', 1)[0] + '/status-reports'
