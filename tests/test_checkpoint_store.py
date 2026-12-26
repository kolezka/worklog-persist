"""Checkpoint store: staging, confirmation from fetched content, binding, safe storage.

Run: PYTEST_ADDOPTS=tests/test_checkpoint_store.py make test
"""
import json
import os
import pathlib
import subprocess
import sys

import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import checkpoint_store as cs  # noqa: E402

RECORD = "rec-abc123"
TITLE = "2026-11-30 store wired"
T1, T2 = "2026-11-30 first step", "2026-11-30 second step"
U1, U2 = "https://wiki.example/doc/first-u1", "https://wiki.example/doc/second-u2"
BODY = "## Done\n\n- wired the store\n- tests green\n"
SECTIONS = {"Status": "In progress, store done.", "Next action": "- hook it up"}
CHILD_URL = "https://wiki.example/doc/store-wired-xyz789"
SECRET = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"


@pytest.fixture(autouse=True)
def state_home(tmp_path, monkeypatch):
    home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    return home


def state_dir(home):
    return home.joinpath(*cs.STATE_SUBDIRS)


def state_file(home, scope="scope-a"):
    return state_dir(home) / f"{cs.hashlib.sha256(scope.encode()).hexdigest()}.json"


def child_doc(body=BODY, *, doc_id="child-1", title=TITLE, parent=RECORD, url=CHILD_URL):
    return {"id": doc_id, "parentDocumentId": parent, "title": title, "text": body, "url": url}


def record_doc(sections=SECTIONS, links=(CHILD_URL,), *, doc_id=RECORD, extra="", checkpoints=None):
    parts = ["Intro line."]
    for name, value in sections.items():
        parts.append(f"## {name}\n\n{value}\n")
    if checkpoints is None:
        checkpoints = "\n".join(f"- [cp]({u})" for u in links)
    parts.append(f"## Checkpoints\n\n{checkpoints}\n")
    return {"id": doc_id, "parentDocumentId": None, "title": "task", "text": "\n".join(parts) + extra, "url": "https://wiki.example/doc/task-r1"}


def deliver(store, body=BODY, sections=SECTIONS, title=TITLE, url=CHILD_URL, doc_id="child-1"):
    store.observe(child_doc(body, doc_id=doc_id, title=title, url=url))
    store.observe(record_doc(sections, links=(url,)))


# Staging -----------------------------------------------------------------


def test_stage_returns_entry_and_is_idempotent():
    store = cs.CheckpointStore("scope-a")
    first = store.stage(RECORD, TITLE, BODY, SECTIONS)
    assert store.stage(RECORD, TITLE, BODY, SECTIONS) == first
    assert store.entries() == [
        {"record": RECORD, "title": TITLE, "body": BODY, "sections": SECTIONS, "child": None, "url": None, "held": False, "index": None, "record_confirmed": False}
    ]


def test_same_key_with_other_intent_is_refused_and_keeps_first(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    before = state_file(state_home).read_bytes()
    with pytest.raises(cs.CheckpointConflict):
        store.stage(RECORD, TITLE, BODY + "changed", SECTIONS)
    with pytest.raises(cs.CheckpointConflict):
        store.stage(RECORD, TITLE, BODY, {"Status": "other"})
    assert state_file(state_home).read_bytes() == before


@pytest.mark.parametrize(
    "args",
    [
        ("", TITLE, BODY, {}),
        ("bad id", TITLE, BODY, {}),
        (RECORD, "Checkpoint without date", BODY, {}),
        (RECORD, "Checkpoint 2026-11-30 date not first", BODY, {}),
        (RECORD, "2026-11-30", BODY, {}),
        (RECORD, "2026-11-30 two\nlines", BODY, {}),
        (RECORD, TITLE + " ", BODY, {}),
        (RECORD, f"2026-11-30 {SECRET}", BODY, {}),
        (RECORD, TITLE, BODY, {"Checkpoints": "x"}),
        (RECORD, TITLE, BODY, {"## Status": "x"}),
        (RECORD, TITLE, None, {}),
    ],
)
def test_invalid_stage_input_is_rejected(args, state_home):
    with pytest.raises(ValueError):
        cs.CheckpointStore("scope-a").stage(*args)
    assert not state_file(state_home).exists()


def test_multiple_entries_keep_staging_order_and_filter_by_record():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, T1, BODY, SECTIONS)
    store.stage("rec-other", "2026-11-30 elsewhere", BODY, SECTIONS)
    store.stage(RECORD, T2, BODY, SECTIONS)
    assert [r["title"] for r in store.entries()] == [T1, "2026-11-30 elsewhere", T2]
    assert [r["title"] for r in store.entries(RECORD)] == [T1, T2]


# Redaction ---------------------------------------------------------------


def test_secrets_are_redacted_before_disk_and_in_entries(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, f"token: {SECRET}\n", {"Status": f"key {SECRET}"})
    assert SECRET not in state_file(state_home).read_text()
    row = store.entries()[0]
    assert SECRET not in row["body"] and "<REDACTED:" in row["body"]
    assert SECRET not in row["sections"]["Status"]


def test_observed_text_is_compared_raw_never_redacted_into_a_match():
    store = cs.CheckpointStore("scope-a")
    staged = store.stage(RECORD, TITLE, f"token: {SECRET}\n", {"Status": f"key {SECRET}"})
    # The live doc still holds the raw secret: it is not what was intended.
    store.observe(child_doc(f"token: {SECRET}\n"))
    assert store.entries()[0]["child"] is None
    # The doc written from entries() holds the redacted text: it matches.
    store.observe(child_doc(staged["body"]))
    assert store.entries()[0]["child"] == "child-1"
    store.observe(record_doc({"Status": f"key {SECRET}"}))
    assert len(store.entries()) == 1
    store.observe(record_doc(staged["sections"]))
    assert store.entries() == []


def test_observed_text_is_not_persisted(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    marker = "UNIQUE-OBSERVED-MARKER-41"
    store.observe(child_doc())
    store.observe(record_doc({"Status": "stale"}, extra=f"\n{marker}\n"))
    raw = state_file(state_home).read_text()
    assert marker not in raw and "Intro line." not in raw


# Confirmation ------------------------------------------------------------


def test_full_delivery_removes_content(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc("\n## Done\r\n\r\n\r\n- wired the store   \r\n- tests green\n\n"))
    assert store.entries()[0]["url"] == CHILD_URL
    store.observe(record_doc())
    assert store.entries() == []
    raw = state_file(state_home).read_text()
    assert "wired the store" not in raw and "hook it up" not in raw


@pytest.mark.parametrize(
    "doc",
    [
        child_doc(parent="rec-other"),
        child_doc(parent=None),
        child_doc(title=TITLE + " (2)"),
        child_doc(title="2026-11-29 store wired"),
        child_doc(BODY + "\nextra line"),
        child_doc("## Done\n\n- wired the store\n- tests green!"),
        child_doc("## Done\n- wired the store\n- tests green"),  # paragraph break removed
        child_doc("## Done\n\n  - wired the store\n- tests green"),  # indent changes Markdown
    ],
)
def test_child_not_confirmed_on_any_mismatch(doc):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(doc)
    assert store.entries()[0]["child"] is None


@pytest.mark.parametrize(
    "url",
    [
        "http://wiki.example/doc/store-wired-xyz789",
        "javascript:alert(1)//doc/x",
        "/doc/store-wired-xyz789",
        "https://user:pw@wiki.example/doc/store-wired-xyz789",
        "https://user@wiki.example/doc/store-wired-xyz789",
        "https://wiki.example/doc/store-wired-xyz789?x=1",
        "https://wiki.example/doc/store-wired-xyz789#h",
        "https://wiki.example/collection/store-wired-xyz789",
        "https://wiki.example/doc/../admin",
        "https://wiki.example/doc/a b",
        "https://wiki.example:99999/doc/store-wired-xyz789",
        "",
    ],
)
def test_child_with_unsafe_url_is_not_confirmed(url):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc(url=url))
    assert store.entries()[0]["child"] is None


def test_partial_success_survives_restart_then_completes():
    cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS)
    cs.CheckpointStore("scope-a").observe(child_doc())
    cs.CheckpointStore("scope-a").observe(record_doc({"Status": "old", "Next action": "- hook it up"}))
    rows = cs.CheckpointStore("scope-a").entries()
    assert len(rows) == 1 and rows[0]["child"] == "child-1"
    cs.CheckpointStore("scope-a").observe(record_doc())
    assert cs.CheckpointStore("scope-a").entries() == []


def test_child_url_with_underscore_in_slug_confirms_child_and_record():
    # A title naming `agents_wait` gives this slug; the entry stayed pending forever.
    url = "https://wiki.example/doc/2026-12-20-agents_wait-watchdog-kills-root-cause-gbXnJEk2Yb"
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc(url=url))
    assert store.entries()[0]["child"] == "child-1" and store.entries()[0]["url"] == url
    store.observe(record_doc(links=(url,)))
    assert store.entries() == []


def test_record_not_confirmed_before_child_even_if_sections_match():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(record_doc())
    assert len(store.entries()) == 1


@pytest.mark.parametrize(
    "doc",
    [
        record_doc(links=()),
        record_doc(links=(CHILD_URL + "0",)),
        record_doc({"Status": SECTIONS["Status"]}),
        record_doc(extra="\n## Status\n\nduplicate heading\n"),
        record_doc(extra="\n## Checkpoints\n\nsecond list\n"),
        record_doc(doc_id="rec-other"),
        record_doc(checkpoints=f"See {CHILD_URL} for details."),  # prose, not a link
        record_doc(checkpoints=f"`[cp]({CHILD_URL})`"),  # code span
        record_doc(checkpoints=f"```\n[cp]({CHILD_URL})\n```"),  # code fence
        record_doc(checkpoints=f"![img]({CHILD_URL})"),  # image, not a link
        record_doc(links=(), extra=f"\n## Related\n\n- [cp]({CHILD_URL})\n"),  # link outside Checkpoints
    ],
)
def test_record_not_confirmed_without_a_real_link_or_live_sections(doc):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc())
    store.observe(doc)
    assert len(store.entries()) == 1


def test_prose_escape_in_child_and_section_preserves_literal_neighbors():
    store = cs.CheckpointStore('scope-a')
    path = 'Script: ~/dir/file'
    code = '~~~sh\n\nrun ~/file\n\n~~~'
    link = '[record](https://example.test/~/record)'
    body = '\n\n'.join((code, path, link))
    store.stage(RECORD, TITLE, body, {'Status': path})
    escaped = r'Script: \~/dir/file'
    store.observe(child_doc(body.replace(path, escaped)))
    assert store.entries()[0]['child'] == 'child-1'
    store.observe(record_doc({'Status': r'Script: \~/other/file'}))
    assert store.entries()
    store.observe(record_doc({'Status': escaped}))
    assert store.entries() == []


@pytest.mark.parametrize('body', [
    '<pre>\n\nScript: ~/dir/file\n\n</pre>',
    '[target](\n ~/dir/file)',
    '```bad`info\n\n```\n\nScript: ~/dir/file\n\n```',
])
def test_ambiguous_context_does_not_confirm_child(body):
    store = cs.CheckpointStore('scope-a')
    store.stage(RECORD, TITLE, body, {})
    store.observe(child_doc(body.replace('~/dir', r'\~/dir')))
    assert store.entries()[0]['child'] is None


def test_relative_link_to_child_path_counts():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc())
    store.observe(record_doc(links=("/doc/store-wired-xyz789",)))
    assert store.entries() == []


def test_duplicate_titles_under_record_only_matching_body_confirms():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.observe(child_doc("someone else's note", doc_id="dup-1", url="https://wiki.example/doc/dup-1"))
    assert store.entries()[0]["child"] is None
    store.observe(child_doc())
    store.observe(child_doc(doc_id="dup-2", url="https://wiki.example/doc/dup-2"))
    row = store.entries()[0]
    assert (row["child"], row["url"]) == ("child-1", CHILD_URL)


def test_one_document_never_confirms_two_entries():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.stage("rec-other", TITLE, BODY, SECTIONS)
    store.observe(child_doc())
    store.observe(child_doc(parent="rec-other"))
    assert [r["child"] for r in store.entries()] == ["child-1", None]


def test_later_status_does_not_acknowledge_an_unverified_earlier_patch():
    store = cs.CheckpointStore("scope-a")
    s2 = {"Status": "second"}
    store.stage(RECORD, T1, "one", {"Status": "first"})
    store.stage(RECORD, T2, "two", s2)
    store.observe(child_doc("two", doc_id="c2", title=T2, url=U2))
    store.observe(record_doc(s2, links=(U2,)))
    assert [r["title"] for r in store.entries()] == [T1, T2]  # first never written
    store.observe(child_doc("one", doc_id="c1", title=T1, url=U1))
    store.observe(record_doc(s2, links=(U1, U2)))
    assert [r['title'] for r in store.entries()] == [T1, T2]
    store.observe(record_doc({'Status': 'first'}, links=(U1, U2)))
    assert [r['title'] for r in store.entries()] == [T2]
    store.observe(record_doc(s2, links=(U1, U2)))
    assert store.entries() == []


def test_superseded_sections_require_the_whole_current_projection(state_home):
    store = cs.CheckpointStore('scope-a')
    original = {'Verified facts': 'old', 'Blockers': 'retained'}
    store.stage(RECORD, T1, 'one', original)
    store.stage('rec-other', T2, 'other', {'Verified facts': 'unrelated'})
    store.stage(RECORD, T2, 'two', {'Verified facts': 'intermediate', 'Decisions': 'later only'})
    store.stage(RECORD, TITLE, BODY, {'Verified facts': 'new'})
    store.observe(child_doc('one', doc_id='c1', title=T1, url=U1))
    current = {'Verified facts': 'new', 'Decisions': 'later only', 'Blockers': 'retained'}
    before = state_file(state_home).read_bytes()
    for wrong in (
        record_doc(current, links=(U2,)),
        record_doc(current, links=(U1,), extra='\n## Verified facts\n\nnew'),
        record_doc(current, links=(U1,), extra='\n## Checkpoints\n'),
        record_doc({**current, 'Verified facts': 'unrelated'}, links=(U1,)),
        record_doc({**current, 'Verified facts': 'intermediate'}, links=(U1,)),
        record_doc({**current, 'Blockers': 'manual edit'}, links=(U1,)),
        record_doc({'Verified facts': 'new', 'Blockers': 'retained'}, links=(U1,)),
        record_doc(current, links=(), extra=f'\n## Related\n\n[cp]({U1})'),
    ):
        store.observe(wrong)
        assert state_file(state_home).read_bytes() == before
    store.observe(record_doc(current, links=(U1,)))
    assert [r['title'] for r in store.entries(RECORD)] == [T2, TITLE]
    assert len(store.entries('rec-other')) == 1
    assert store.stage(RECORD, T1, 'one', original) is None
    with pytest.raises(cs.CheckpointConflict):
        store.stage(RECORD, T1, 'one', current)


@pytest.mark.parametrize('barrier', ['held', 'index', 'later-index', 'status', 'other-record'])
def test_supersession_never_skips_a_barrier(barrier):
    store = cs.CheckpointStore('scope-a')
    index = {'id': 'tasks', 'line': '- exact row'}
    key = 'Status' if barrier == 'status' else 'Verified facts'
    store.stage(RECORD, T1, 'one', {key: 'old'}, index=index if barrier == 'index' else None)
    if barrier == 'held':
        store.hold(RECORD, True)
    store.stage('other' if barrier == 'other-record' else RECORD, T2, 'two', {key: 'new'},
                index=index if barrier == 'later-index' else None)
    store.observe(child_doc('one', doc_id='c1', title=T1, url=U1))
    before = store.entries()
    store.observe(record_doc({key: 'new'}, links=(U1, U2)) | {'parentDocumentId': 'tasks'})
    assert store.entries() == before


def test_older_entry_closes_alone_when_newer_is_not_applied():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, T1, "one", {"Status": "first"})
    store.stage(RECORD, T2, "two", {"Status": "second"})
    store.observe(child_doc("one", doc_id="c1", title=T1, url=U1))
    store.observe(record_doc({"Status": "first"}, links=(U1,)))
    assert [r["title"] for r in store.entries()] == [T2]


def test_restage_after_delivery_is_noop_and_other_intent_conflicts():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    deliver(store)
    assert store.stage(RECORD, TITLE, BODY, SECTIONS) is None
    assert store.entries() == []
    with pytest.raises(cs.CheckpointConflict):
        store.stage(RECORD, TITLE, "different", SECTIONS)


def test_malformed_observation_is_rejected():
    store = cs.CheckpointStore("scope-a")
    with pytest.raises(ValueError):
        store.observe({"id": "x", "title": "t", "text": None, "url": "u"})


# Hold --------------------------------------------------------------------


def test_hold_marks_oldest_entry_and_survives_restart():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, T1, "one", {})
    store.stage(RECORD, T2, "two", {})
    assert store.hold(RECORD, True)["title"] == T1
    assert [r["held"] for r in cs.CheckpointStore("scope-a").entries()] == [True, False]
    store.hold(RECORD, False)
    assert [r["held"] for r in store.entries()] == [False, False]


def test_hold_does_not_confirm_and_held_entry_still_confirms_from_readback():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.hold(RECORD, True)
    assert store.entries()[0]["child"] is None
    deliver(store)
    assert store.entries() == []


def test_hold_without_pending_entry_or_bad_flag_is_refused():
    store = cs.CheckpointStore("scope-a")
    with pytest.raises(LookupError):
        store.hold(RECORD, True)
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    with pytest.raises(ValueError):
        store.hold(RECORD, "yes")
    assert store.entries()[0]["held"] is False


# Session binding ---------------------------------------------------------


def test_bind_roundtrip_clear_and_restart(state_home):
    store = cs.CheckpointStore("scope-a")
    session = "session-7f3e-secret-ish"
    assert store.bound(session) is None
    store.bind(session, RECORD)
    assert cs.CheckpointStore("scope-a").bound(session) == RECORD
    assert store.bound("other-session") is None
    assert session not in state_file(state_home).read_text()
    store.bind(session, None)
    assert store.bound(session) is None


def test_bind_is_scoped_and_validated(state_home):
    a, b = cs.CheckpointStore("scope-a"), cs.CheckpointStore("scope-b")
    a.bind("s1", RECORD)
    assert b.bound("s1") is None
    for session, record in (("", RECORD), ("s1", "bad id"), ("s1", 42), (None, RECORD)):
        with pytest.raises(ValueError):
            a.bind(session, record)
    assert a.bound("s1") == RECORD


def test_bindings_do_not_disturb_entries():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    store.bind("s1", RECORD)
    deliver(store)
    assert store.entries() == [] and store.bound("s1") == RECORD


# Scope and restart -------------------------------------------------------


def test_scopes_are_isolated():
    a, b = cs.CheckpointStore("scope-a"), cs.CheckpointStore("scope-b")
    a.stage(RECORD, TITLE, BODY, SECTIONS)
    b.stage(RECORD, TITLE, BODY, SECTIONS)
    deliver(a)
    assert a.entries() == []
    assert len(b.entries()) == 1 and b.entries()[0]["child"] is None


def test_state_of_another_scope_is_refused(state_home):
    cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS)
    other = state_file(state_home, "scope-b")
    other.write_bytes(state_file(state_home).read_bytes())
    os.chmod(other, 0o600)
    with pytest.raises(cs.CheckpointStoreError, match="scope"):
        cs.CheckpointStore("scope-b").entries()


def _python(code):
    return [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import checkpoint_store as cs\n{code}"]


def test_state_survives_a_new_process(state_home):
    env = {**os.environ, "XDG_STATE_HOME": str(state_home)}
    subprocess.run(_python(f"cs.CheckpointStore('scope-a').stage({RECORD!r}, {TITLE!r}, 'from child process', {{}})"), env=env, check=True)
    assert [r["body"] for r in cs.CheckpointStore("scope-a").entries()] == ["from child process"]


def test_concurrent_processes_lose_no_entries(state_home):
    env = {**os.environ, "XDG_STATE_HOME": str(state_home)}
    code = "s = cs.CheckpointStore('scope-a')\nfor i in range(15): s.stage('rec-{p}', f'2026-11-30 step {{i}}', 'b', {{}})"
    procs = [subprocess.Popen(_python(code.format(p=p)), env=env) for p in range(4)]
    assert [p.wait() for p in procs] == [0, 0, 0, 0]
    rows = cs.CheckpointStore("scope-a").entries()
    assert len({(r["record"], r["title"]) for r in rows}) == 60


# Storage safety ----------------------------------------------------------


def test_files_are_private(state_home):
    cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS)
    assert state_dir(state_home).stat().st_mode & 0o777 == 0o700
    assert state_file(state_home).stat().st_mode & 0o777 == 0o600
    assert not [p for p in state_dir(state_home).iterdir() if ".tmp." in p.name]


def test_shared_app_dir_from_default_umask_is_accepted(state_home):
    app = state_home / cs.APP_DIR
    app.mkdir(parents=True)
    os.chmod(app, 0o755)  # as persistence-state.sh and stop_guard leave it
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    assert len(store.entries()) == 1
    assert state_dir(state_home).stat().st_mode & 0o777 == 0o700


def test_writable_shared_app_dir_is_refused(state_home):
    app = state_home / cs.APP_DIR
    app.mkdir(parents=True)
    os.chmod(app, 0o775)
    with pytest.raises(cs.CheckpointStoreError, match="writable by group or others"):
        cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS)
    assert not state_dir(state_home).exists() or not any(state_dir(state_home).iterdir())


def test_non_private_store_dir_or_file_is_refused(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    os.chmod(state_file(state_home), 0o644)
    with pytest.raises(cs.CheckpointStoreError, match="group or others"):
        store.entries()
    os.chmod(state_file(state_home), 0o600)
    os.chmod(state_dir(state_home), 0o755)
    with pytest.raises(cs.CheckpointStoreError, match="group or others"):
        store.entries()


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"version": 2}', b"\xff\xfe"])
def test_malformed_state_fails_visibly_and_is_untouched(state_home, content):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    path = state_file(state_home)
    path.write_bytes(content)
    calls = (
        store.entries,
        lambda: store.stage(RECORD, "2026-12-01 next", "b", {}),
        lambda: store.observe(child_doc()),
        lambda: store.hold(RECORD, True),
        lambda: store.bind("s1", RECORD),
        lambda: store.bound("s1"),
    )
    for call in calls:
        with pytest.raises(cs.CheckpointStoreError, match="malformed"):
            call()
    assert path.read_bytes() == content


@pytest.mark.parametrize(
    "tamper,match",
    [
        (lambda s: s["entries"][0].update(child="c1"), "together"),
        (lambda s: s["entries"][0].update(child="c1", url="https://evil.example/x"), "child or url"),
        (lambda s: s["entries"][0].update(held=1), "held"),
        (lambda s: s["bindings"].update(k="bad id"), "bindings"),
        (lambda s: s["entries"].append(dict(s["entries"][0])), "duplicate"),
    ],
)
def test_tampered_state_fails_visibly(state_home, tamper, match):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    path = state_file(state_home)
    state = json.loads(path.read_text())
    tamper(state)
    path.write_text(json.dumps(state))
    with pytest.raises(cs.CheckpointStoreError, match=match):
        store.entries()


def test_symlinked_state_file_is_refused(state_home, tmp_path):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    target = tmp_path / "elsewhere.json"
    path = state_file(state_home)
    target.write_bytes(path.read_bytes())
    os.chmod(target, 0o600)
    before = target.read_bytes()
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(cs.CheckpointStoreError, match="unsafe state file"):
        store.entries()
    with pytest.raises(cs.CheckpointStoreError):
        store.stage(RECORD, "2026-12-01 next", "b", {})
    assert path.is_symlink() and target.read_bytes() == before


@pytest.mark.parametrize("which", [cs.APP_DIR, cs.STORE_DIR])
def test_symlinked_state_directory_is_refused(state_home, tmp_path, which):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    if which == cs.APP_DIR:
        state_home.mkdir(parents=True)
        (state_home / cs.APP_DIR).symlink_to(real)
    else:
        (state_home / cs.APP_DIR).mkdir(parents=True, mode=0o700)
        state_dir(state_home).symlink_to(real)
    with pytest.raises(cs.CheckpointStoreError, match="unsafe state directory"):
        cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS)
    assert list(real.iterdir()) == []


def test_symlinked_lock_file_is_refused(state_home, tmp_path):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    lock = state_file(state_home).with_suffix(".lock")
    lock.unlink()
    lock.symlink_to(tmp_path / "victim")
    with pytest.raises(cs.CheckpointStoreError, match="unsafe lock file"):
        store.entries()
    assert not (tmp_path / "victim").exists()


def test_relative_state_home_is_refused(monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", "relative/dir")
    with pytest.raises(cs.CheckpointStoreError, match="absolute"):
        cs.CheckpointStore("scope-a")


def test_failed_write_leaves_previous_state_and_no_temp(state_home, monkeypatch):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    before = state_file(state_home).read_bytes()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(cs.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store.stage(RECORD, "2026-12-01 next", "b", {})
    assert state_file(state_home).read_bytes() == before
    assert not [p for p in state_dir(state_home).iterdir() if ".tmp." in p.name]


# Tasks index phase -------------------------------------------------------

TASKS = "tasks-1"
ROW = "- **[store wired](https://wiki.example/doc/task-r1)** (blocked, 2026-11-30)"
INDEX = {"id": TASKS, "line": ROW}


def index_doc(rows, *, doc_id=TASKS):
    text = "Intro.\n\n" + "\n".join(rows) + "\n"
    return {"id": doc_id, "parentDocumentId": None, "title": "Tasks", "text": text, "url": "https://wiki.example/doc/tasks-t1"}


def record_under(parent=TASKS, **kw):
    return record_doc(**kw) | {"parentDocumentId": parent}


def staged_with_index(index=INDEX):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS, index=index)
    store.observe(child_doc())
    return store


def test_index_entry_exposes_fields_and_default_entry_has_none():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS, index=INDEX)
    store.stage("rec-other", TITLE, BODY, SECTIONS)
    rows = store.entries()
    assert (rows[0]["index"], rows[0]["record_confirmed"]) == (INDEX, False)
    assert (rows[1]["index"], rows[1]["record_confirmed"]) == (None, False)


def test_index_three_phases_remove_only_after_index_row_survives_restart():
    store = staged_with_index()
    store.observe(index_doc([ROW]))  # index before record: not enough
    assert store.entries()[0]["record_confirmed"] is False
    store.observe(record_under())
    rows = cs.CheckpointStore("scope-a").entries()
    assert len(rows) == 1 and rows[0]["record_confirmed"] is True
    cs.CheckpointStore("scope-a").observe(index_doc(["- other row", ROW]))
    assert cs.CheckpointStore("scope-a").entries() == []
    assert cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS, index=INDEX) is None


@pytest.mark.parametrize("parent", [None, "tasks-2", RECORD])
def test_index_record_under_wrong_parent_is_not_confirmed(parent):
    store = staged_with_index()
    store.observe(record_under(parent))
    assert store.entries()[0]["record_confirmed"] is False


@pytest.mark.parametrize(
    "doc",
    [
        index_doc([ROW], doc_id="tasks-2"),
        index_doc([ROW, ROW]),
        index_doc([ROW.replace("blocked", "active")]),
        index_doc([ROW + " extra"]),
        index_doc(["  " + ROW]),
        index_doc([]),
        index_doc([f"`{ROW}`"]),
        index_doc(["```", ROW, "```"]),
    ],
)
def test_index_not_confirmed_without_exactly_one_intended_row(doc):
    store = staged_with_index()
    store.observe(record_under())
    store.observe(doc)
    rows = store.entries()
    assert len(rows) == 1 and rows[0]["record_confirmed"] is True


@pytest.mark.parametrize(
    "row",
    [
        ROW,
        ROW + "   ",
        "* " + ROW[2:],
        "+ " + ROW[2:],
        "- __[store wired](https://wiki.example/doc/task-r1)__ (blocked, 2026-11-30)",
    ],
)
def test_index_accepts_outline_equivalent_bullet_and_strong_spellings(row):
    store = staged_with_index()
    store.observe(record_under())
    store.observe(index_doc([row]))
    assert store.entries() == []


def test_index_does_not_close_a_later_entry_first():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, T1, "one", {"Status": "first"}, index={"id": TASKS, "line": "- row one"})
    store.stage(RECORD, T2, "two", {"Status": "second"}, index={"id": TASKS, "line": "- row two"})
    store.observe(index_doc(["- row two"]))
    assert [r["title"] for r in store.entries()] == [T1, T2]


def test_index_is_part_of_intent():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS, index=INDEX)
    assert store.stage(RECORD, TITLE, BODY, SECTIONS, index=dict(INDEX))["index"] == INDEX
    for other in (None, {"id": TASKS, "line": ROW + "!"}, {"id": "tasks-2", "line": ROW}):
        with pytest.raises(cs.CheckpointConflict):
            store.stage(RECORD, TITLE, BODY, SECTIONS, index=other)


def test_default_intent_digest_is_unchanged(state_home):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS)
    deliver(store)
    state = json.loads(state_file(state_home).read_text())
    assert state["delivered"][cs._digest(RECORD, TITLE)] == cs._digest(RECORD, TITLE, BODY, SECTIONS)


def test_index_row_is_redacted(state_home):
    store = cs.CheckpointStore("scope-a")
    row = store.stage(RECORD, TITLE, BODY, SECTIONS, index={"id": TASKS, "line": f"- task {SECRET}"})["index"]["line"]
    assert SECRET not in row and SECRET not in state_file(state_home).read_text()


@pytest.mark.parametrize(
    "index",
    [
        {"id": TASKS},
        {"id": TASKS, "line": ROW, "x": 1},
        {"id": "bad id", "line": ROW},
        {"id": TASKS, "line": "a\nb"},
        {"id": TASKS, "line": "  "},
        "tasks-1",
    ],
)
def test_invalid_index_is_rejected(index, state_home):
    with pytest.raises(ValueError):
        cs.CheckpointStore("scope-a").stage(RECORD, TITLE, BODY, SECTIONS, index=index)
    assert not state_file(state_home).exists()


@pytest.mark.parametrize(
    "tamper",
    [
        lambda e: e.update(record_confirmed=True, index=None),
        lambda e: e.update(record_confirmed="yes"),
        lambda e: e.update(index={"id": "bad id", "line": ROW}),
        lambda e: e.pop("record_confirmed"),
    ],
)
def test_tampered_index_state_fails_visibly(state_home, tamper):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, BODY, SECTIONS, index=INDEX)
    path = state_file(state_home)
    state = json.loads(path.read_text())
    tamper(state["entries"][0])
    path.write_text(json.dumps(state))
    with pytest.raises(cs.CheckpointStoreError, match="malformed"):
        store.entries()


# Outline re-serializes list markers as `*` and escapes a literal `*` in prose.
STAGED_LIST = "## Done\n\n- built the card\n+ ran SIL_*_DIR checks\n  - nested item\n\nPlain SIL_*_DIR line."
OUTLINE_LIST = "## Done\n\n* built the card\n* ran SIL_\\*_DIR checks\n  * nested item\n\nPlain SIL_\\*_DIR line."


def test_outline_list_markers_and_star_escape_confirm_child_and_sections():
    store = cs.CheckpointStore("scope-a")
    sections = {"Verified facts": "- tests green\n- SIL_*_DIR isolated", "Next action": "None"}
    store.stage(RECORD, TITLE, STAGED_LIST, sections)
    store.observe(child_doc(OUTLINE_LIST))
    assert store.entries()[0]["child"] == "child-1"
    store.observe(record_doc({"Verified facts": "* tests green\n* SIL_\\*_DIR isolated", "Next action": "None"}))
    assert store.entries() == []


@pytest.mark.parametrize(("staged", "observed"), [
    ("- built the card", "* built the card, twice"),
    ("```\n- literal\n```", "```\n* literal\n```"),
    ("~~~\nSIL_*_DIR\n~~~", "~~~\nSIL_\\*_DIR\n~~~"),
    ("    - indented code", "    * indented code"),
    ("Intro\n\n    SIL_*_DIR", "Intro\n\n    SIL_\\*_DIR"),
    ("Run `a*b` now.", "Run `a\\*b` now."),
    ("- a\n\n```\n- b\n```", "* a\n\n```\n* b\n```"),
])
def test_list_and_escape_folding_keeps_literal_and_changed_text_pending(staged, observed):
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, staged, {})
    store.observe(child_doc(observed))
    assert store.entries()[0]["child"] is None


# A checkpoint body shaped like one that stayed pending, and Outline's readback of it. Prose
# `<class>` must not disable list folding, and Outline puts a blank line between a paragraph and its list.
STAGED_PROSE = (
    "Work since the session start.\n\n"
    "- Renamed two old items and read them back (#12, #13).\n"
    "- Added the command tool record <class> [<pr>] (writes one row, prints the message).\n"
    "- Tests: 11/11 with a negative control; 99/99 for the wrapper; a < b holds.\n"
    "- Lab run in throwaway containers, no network, fake API: accept and reject work, refusals write nothing.\n"
    "- Commit abc1234 pushed (remote SHA matches), PR #7 opened.\n\n"
    "Decisions:\n"
    "- Opened the PR without a second review, because the owner asked for it.\n"
    "- Used a JSONL log, because it needs no new dependency.\n\n"
    "Unverified: the real click path.\n\n"
    "Record: [example-task](https://wiki.example/doc/example-task-AbCdEf1234)\n"
)
OUTLINE_PROSE = (
    STAGED_PROSE.replace("\n- ", "\n* ").replace("Decisions:\n", "Decisions:\n\n") + "\n"
)


def test_outline_rendering_with_prose_placeholders_confirms_child():
    assert OUTLINE_PROSE.count("\n* ") == 7 and "Decisions:\n\n* " in OUTLINE_PROSE
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, STAGED_PROSE, {})
    store.observe(child_doc(OUTLINE_PROSE))
    assert store.entries()[0]["child"] == "child-1"


@pytest.mark.parametrize(("staged", "observed"), [
    ("Decisions:\n- a\n- b", "Decisions:\n\n* a\n* b"),
    ("Decisions:\n+ a", "Decisions:\n\n- a"),
    ("Run tool <class> [<pr>] first.\n\n- a", "Run tool <class> [<pr>] first.\n\n* a"),
    ("- run <cmd> with a < b\n- done", "* run <cmd> with a < b\n* done"),
    ("Steps for <name>:\n- one\n  - nested", "Steps for <name>:\n\n* one\n  * nested"),
    ("Intro.\n\nDecisions:\n- a\n\nOutro.", "Intro.\n\nDecisions:\n\n* a\n\nOutro."),
])
def test_outline_equivalent_lists_normalize_equal(staged, observed):
    assert cs._normalize(staged) == cs._normalize(observed)


@pytest.mark.parametrize(("staged", "observed"), [
    ("Decisions:\n- a\n- b", "Decisions:\n\n* a\n* c"),  # changed word
    ("Decisions:\n- a\n- b", "Decisions:\n\n* a"),  # removed bullet
    ("Decisions:\n- a\n- b", "Decisions:\n\n* b\n* a"),  # reordered items
    ("Run <class> now.\n\n- a", "Run <kind> now.\n\n* a"),  # changed placeholder
    ("One line.\nTwo line.", "One line.\n\nTwo line."),  # paragraphs, not a list
    ("## Done\n- a", "## Done\n\n* a"),  # heading, not a paragraph
    ("<pre>\n\n- x\n\n</pre>", "<pre>\n\n* x\n\n</pre>"),  # raw HTML block
    ("<div>\n- x\n</div>", "<div>\n\n* x\n</div>"),
    ("<!--\n\n- x\n\n-->", "<!--\n\n* x\n\n-->"),  # HTML comment
    ("<widget>\n- x", "<widget>\n\n* x"),  # a lone tag line starts an HTML block
    ("$$\n\n- x\n\n$$", "$$\n\n* x\n\n$$"),  # math
    ("Intro:\n```\n- a\n```", "Intro:\n\n```\n* a\n```"),  # fenced code
    ("Intro:\n    - a", "Intro:\n\n    * a"),  # indented code
])
def test_outline_list_folding_keeps_changed_or_literal_text_different(staged, observed):
    assert cs._normalize(staged) != cs._normalize(observed)


# Outline's readback of a handoff checkpoint that stayed pending: it escapes `~/` in prose
# next to code spans, puts blank lines before an ordered list that interrupts a paragraph,
# and joins an item's unindented continuation line to it with a space.
STAGED_HANDOFF = (
    "**Done**\n"
    "- host ~/synergy-brain at abc1234 with `shared` not initialized.\n\n"
    "**Remains** (each step shown first)\n"
    "1. Run `git -C ~/synergy-brain submodule update --init shared`.\n"
    "2. Back up ~/.openclaw/openclaw.json; run `openclaw config validate`.\n"
    "3. Call the report; it returns ok.\n"
    "Rollback: restore the backup, then reload.\n\n"
    "Record: [example-task](https://wiki.example/doc/example-task-AbCdEf1234)\n"
)
OUTLINE_HANDOFF = (
    "**Done**\n\n"
    "* host \\~/synergy-brain at abc1234 with `shared` not initialized.\n\n"
    "**Remains** (each step shown first)\n\n\n"
    "1. Run `git -C ~/synergy-brain submodule update --init shared`.\n"
    "2. Back up \\~/.openclaw/openclaw.json; run `openclaw config validate`.\n"
    "3. Call the report; it returns ok. Rollback: restore the backup, then reload.\n\n"
    "Record: [example-task](https://wiki.example/doc/example-task-AbCdEf1234)\n"
)


def test_outline_handoff_rendering_confirms_child():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, STAGED_HANDOFF, {})
    store.observe(child_doc(OUTLINE_HANDOFF))
    assert store.entries()[0]["child"] == "child-1"


@pytest.mark.parametrize(("staged", "observed"), [
    ("Path ~/a and `code`.", "Path \\~/a and `code`."),
    ("Run `cd ~/a` in ~/b.", "Run `cd ~/a` in \\~/b."),
    ("Copy (~/.a/b) and `code`.", "Copy (\\~/.a/b) and `code`."),
    ("Steps:\n1. one\n2. two", "Steps:\n\n\n1. one\n2. two"),
    ("- a\nmore of a\n- b", "* a more of a\n* b"),
    ("1. a\nmore of a", "1. a more of a"),
])
def test_outline_prose_rendering_normalizes_equal(staged, observed):
    assert cs._normalize(staged) == cs._normalize(observed)


@pytest.mark.parametrize(("staged", "observed"), [
    ("Run `cd ~/a` now.", "Run `cd \\~/a` now."),  # an escape inside a code span is a real change
    ("Path ~/a and `code`.", "Path \\~/b and `code`."),  # changed path
    ("Copy (~/a) and `code`.", "Copy (\\~/b) and `code`."),  # changed path in parentheses
    ("Path ~/a and ` open span.", "Path \\~/a and ` open span."),  # unbalanced backtick
    ("Intro\n2. x", "Intro\n\n2. x"),  # only a list starting at 1 interrupts a paragraph
    ("- a\n# Heading", "* a # Heading"),  # a heading is not a lazy continuation
    ("- a\n> quote", "* a > quote"),  # nor is a block quote
    ("- a\nmore", "* a\n\nmore"),  # Outline kept it as its own paragraph
    ("- a\nmore", "* a more, changed"),  # changed continuation text
])
def test_outline_prose_folding_keeps_changed_or_ambiguous_text_different(staged, observed):
    assert cs._normalize(staged) != cs._normalize(observed)


# Outline escapes a literal `*` in prose as `\*` even when the same list has a code span.
STAGED_STARS = "* `a.py --check` exit 1\n* anchors: attempt-*.mjs, remote-*.mjs, route:*."
OUTLINE_STARS = "* `a.py --check` exit 1\n* anchors: attempt-*.mjs, remote-\\*.mjs, route:\\*."


def test_escaped_star_next_to_code_span_normalizes_equal():
    assert cs._normalize(STAGED_STARS) == cs._normalize(OUTLINE_STARS)


def test_escaped_star_next_to_code_span_confirms_child():
    store = cs.CheckpointStore("scope-a")
    store.stage(RECORD, TITLE, STAGED_STARS, {})
    store.observe(child_doc(OUTLINE_STARS))
    assert store.entries()[0]["child"] == "child-1"


@pytest.mark.parametrize(("staged", "observed"), [
    ("Run `a.py` on x-*.mjs and [doc](http://h/d).", "Run `a.py` on x-\\*.mjs and [doc](http://h/d)."),
    ("- `a` and *\n- [x](http://h/(a)b) and *", "* `a` and \\*\n* [x](http://h/(a)b) and \\*"),
    ("Use ``a`b`` on *.py.", "Use ``a`b`` on \\*.py."),
    ("[a*b](http://h/c) then *", "[a\\*b](http://h/c) then \\*"),
])
def test_escaped_star_outside_code_and_links_normalizes_equal(staged, observed):
    assert cs._normalize(staged) == cs._normalize(observed)


@pytest.mark.parametrize(("staged", "observed"), [
    ("`a\\*b`", "`a*b`"),  # escape inside a code span
    ("[x](http://h/a\\*b)", "[x](http://h/a*b)"),  # escape inside a link destination
    ("<http://h/a\\*b>", "<http://h/a*b>"),  # escape inside an autolink
    ("* `a.py` exit 1\n* remote-*.mjs", "* `a.py` exit 2\n* remote-\\*.mjs"),  # real word change
    ("* `a.py` and remote-*.mjs", "* `a.py` and remote-\\*.cjs"),  # real change after the span
    ("x ` y *", "x ` y \\*"),  # unbalanced backtick run
    ("``a` *", "``a` \\*"),  # runs of unequal length never close
    ("`a\nb\\*c`", "`a\nb*c`"),  # code span across lines
    ("\\` y *", "\\` y \\*"),  # escaped backtick
    ("[x](http://h/a *b) *", "[x](http://h/a *b) \\*"),  # destination with a title or space
    ("[x](http://h/a *", "[x](http://h/a \\*"),  # unclosed destination
    ("[x]: http://h/a\\*b", "[x]: http://h/a*b"),  # link reference definition
])
def test_escaped_star_in_code_links_or_ambiguous_lines_stays_different(staged, observed):
    assert cs._normalize(staged) != cs._normalize(observed)
