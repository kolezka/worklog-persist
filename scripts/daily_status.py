#!/usr/bin/env python3
"""Local queue for the daily world status document. It never talks to Outline.

Confirmed task writes add items. One world shares one queue and one refresh clock:
a date with no confirmed document is due at once, otherwise a refresh is due at
most once per interval (`WORKLOG_DAILY_INTERVAL_MIN`, default 60). The agent
writes the operations `render()` plans, and a fetch of the bound document confirms
items whose links it holds.

State lives in `$XDG_STATE_HOME/worklog-persist/daily/<sha256(scope)>.json`,
private, replaced atomically under `flock`, as in checkpoint_store.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # Also work under python -I.
from checkpoint_store import APP_DIR, DOC_ID_RE, FENCE_RE, _check_owned, _safe_doc_url, _state_base  # noqa: E402
from redact import redact  # noqa: E402

VERSION = 1
STORE_DIR = "daily"
CLAIM_SECONDS = 15 * 60
KEEP_LIMIT = 500
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATUSES = ("active", "blocked", "handoff", "complete")
LINK_RE = re.compile(r"(?<!!)\[([^\]\n]*)\]\(\s*<?([^\s<>()]+)>?\s*\)")
RECORD_LINK_RE = re.compile(r"Record: \[([^\]\n]+)\]\(\s*<?([^\s<>()]+)>?\s*\)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
BULLET_RE = re.compile(r"^ {0,3}[-*+] ")
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
TOP_KEYS = {"version", "scope", "items", "seen", "docs", "known", "last_refresh", "claim", "held"}
ITEM_KEYS = {"date", "project", "task", "record_url", "title", "url", "status"}


class DailyStatusError(RuntimeError):
    """State is unsafe, unreadable or malformed. Nothing was written."""


def interval_seconds() -> int:
    raw = os.environ.get("WORKLOG_DAILY_INTERVAL_MIN", "60")
    try:
        minutes = int(raw)
    except ValueError:
        raise DailyStatusError(f"WORKLOG_DAILY_INTERVAL_MIN is not a whole number: {raw!r}") from None
    if minutes < 0:
        raise DailyStatusError("WORKLOG_DAILY_INTERVAL_MIN must not be negative")
    return minutes * 60


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _path(url: str) -> str:
    return urlsplit(url).path if url.startswith("https://") else url


def _plain(text: str) -> str:
    """One line of link text: no brackets, newlines or emphasis markers to break the row."""
    text = " ".join(text.split())
    return text.replace("[", "(").replace("]", ")").replace("*", "").replace("`", "'")


def _short(title: str) -> str:
    return title[11:] if len(title) > 11 and DATE_RE.match(title[:10]) else title


def _item_key(item: dict[str, str]) -> str:
    return _digest(item["date"], item["project"], item["record_url"], item["url"], item["title"])


def item_from_checkpoint(project: str, entry: dict[str, Any]) -> dict[str, str] | None:
    """A daily item for a delivered checkpoint, or None when its body has no record back-link."""
    found = RECORD_LINK_RE.search(entry.get("body") or "")
    if not found or not entry.get("url"):
        return None
    status = (entry.get("sections") or {}).get("Status", "").strip().split()
    return {"date": entry["title"][:10], "project": project, "task": found.group(1),
            "record_url": found.group(2), "title": entry["title"], "url": entry["url"],
            "status": status[0].lower() if status and status[0].lower() in STATUSES else ""}


def _valid_item(item: Any) -> str | None:
    if not isinstance(item, dict) or set(item) != ITEM_KEYS:
        return f"an item needs exactly these fields: {', '.join(sorted(ITEM_KEYS))}"
    if not all(isinstance(v, str) for v in item.values()):
        return "item fields must be strings"
    if not DATE_RE.match(item["date"]):
        return "date must be YYYY-MM-DD"
    for key in ("project", "task", "title"):
        if not item[key].strip() or not item[key].isprintable():
            return f"{key} must be one non-empty line"
    for key in ("record_url", "url"):
        if not _safe_doc_url(item[key]):
            return f"{key} must be an https Outline document link without query or credentials"
    if item["status"] and item["status"] not in STATUSES:
        return f"status must be empty or one of {', '.join(STATUSES)}"
    return None


# Rendering ------------------------------------------------------------------


def _sections(lines: list[str]) -> dict[str, list[tuple[int, int]]]:
    """Level-2 heading text -> (heading index, end index) for every such heading, outside fences."""
    heads: list[tuple[int, int, str]] = []
    fence = False
    for i, line in enumerate(lines):
        if FENCE_RE.match(line):
            fence = not fence
            continue
        m = None if fence else HEADING_RE.match(line)
        if m:
            heads.append((i, len(m.group(1)), m.group(2).strip()))
    found: dict[str, list[tuple[int, int]]] = {}
    for n, (i, level, name) in enumerate(heads):
        if level != 2:
            continue
        end = next((j for j, lvl, _ in heads[n + 1 :] if lvl <= 2), len(lines))
        found.setdefault(name, []).append((i, end))
    return found


def _task_row(line: str, record_url: str) -> bool:
    links = LINK_RE.findall(line)
    return bool(BULLET_RE.match(line)) and bool(links) and _path(links[0][1]) == _path(record_url)


def _row(task_items: list[dict[str, str]], old: str | None) -> str:
    latest = task_items[-1]
    links: dict[str, tuple[str, str]] = {}
    status = latest["status"]
    if old is not None:
        found = LINK_RE.findall(old)
        for text, url in found[1:]:
            links.setdefault(_path(url), (text, url))
        if not status:
            m = re.search(r"\)\**\s*\(([a-z]+)\):", old)
            status = m.group(1) if m and m.group(1) in STATUSES else ""
    for item in task_items:
        if item["url"] != item["record_url"]:
            links.setdefault(_path(item["url"]), (_plain(_short(item["title"])), item["url"]))
    head = f"* **[{_plain(latest['task'])}]({latest['record_url']})**"
    if status:
        head += f" ({status})"
    row = f"{head}: {_plain(_short(latest['title']))}."
    if links:
        row += " Checkpoints: " + ", ".join(f"[{text}]({url})" for text, url in links.values())
    return row


def render(body: str, world: str, date: str, items: list[dict[str, str]]) -> list[dict[str, str]]:
    """Plan the Outline writes that add `items` to the fetched `body` of the day's document.

    Returns `create` for an empty body; otherwise exact-text `patch` and `append`
    operations that leave every other line untouched, or one `replace` when an
    anchor is not unique. An empty list means the body already holds every item.
    """
    projects: dict[str, dict[str, list[dict[str, str]]]] = {}
    for item in items:
        if item["date"] == date:
            projects.setdefault(item["project"], {}).setdefault(_path(item["record_url"]), []).append(item)
    if not projects:
        return []
    if not body.strip():
        text = f"Daily status for {_plain(world)} on {date}. One section per project; task records stay the source of truth."
        for project, tasks in projects.items():
            text += f"\n\n## {_plain(project)}\n\n" + "\n".join(_row(t, None) for t in tasks.values())
        return [{"op": "create", "title": date, "text": redact(text)}]
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections = _sections(lines)
    ops: list[dict[str, str]] = []
    full = list(lines)
    unique = True
    appended: list[str] = []
    for project, tasks in projects.items():
        spans = sections.get(_plain(project), [])
        if len(spans) > 1:
            raise ValueError(f"the daily document has {len(spans)} sections named {project!r}; resolve it by hand")
        if not spans:
            appended.append(f"## {_plain(project)}\n\n" + "\n".join(_row(t, None) for t in tasks.values()))
            continue
        start, end = spans[0]
        added: list[str] = []
        for task_items in tasks.values():
            rows = [i for i in range(start + 1, end) if _task_row(lines[i], task_items[-1]["record_url"])]
            if len(rows) > 1:
                raise ValueError(f"the daily document lists {task_items[-1]['task']!r} twice under {project!r}; resolve it by hand")
            if rows:
                old = lines[rows[0]]
                new = _row(task_items, old)
                if new != old:
                    full[rows[0]] = new
                    unique = unique and body.count(old) == 1
                    ops.append({"op": "patch", "findText": old, "text": new})
            else:
                added.append(_row(task_items, None))
        if added:
            anchor = next((i for i in range(end - 1, start, -1) if lines[i].strip()), start)
            unique = unique and body.count(lines[anchor]) == 1
            full[anchor] = "\n".join([full[anchor], *(([""] if anchor == start else []) + added)])
            ops.append({"op": "patch", "findText": lines[anchor], "text": full[anchor]})
    text = "\n".join(full).rstrip("\n")
    if appended:
        tail = "\n\n" + "\n\n".join(appended)
        text += tail
        ops.append({"op": "append", "text": tail})
    if not unique:
        return [{"op": "replace", "text": redact(text)}]
    return [{**op, "text": redact(op["text"])} for op in ops]


def confirmed(text: str, items: list[dict[str, str]]) -> list[dict[str, str]]:
    """The items whose task row, with the item's own link, sits under the project's heading."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Outline may render `**[x](u)**` as `[**x**](u)` and `*` bullets as `-`.
    sections = _sections(lines)
    done = []
    for item in items:
        spans = sections.get(_plain(item["project"]), [])
        if len(spans) != 1:
            continue
        start, end = spans[0]
        for i in range(start + 1, end):
            if _task_row(lines[i], item["record_url"]):
                targets = {_path(url) for _text, url in LINK_RE.findall(lines[i])}
                if _path(item["url"]) in targets:
                    done.append(item)
                break
    return done


# Storage ----------------------------------------------------------------------


class DailyStore:
    def __init__(self, world: str, status_path: str) -> None:
        if not world or not status_path:
            raise ValueError("a daily status needs a resolved world and status path")
        self.world = world
        self.status_path = status_path
        self.scope = json.dumps([world, status_path], ensure_ascii=False)
        self._name = hashlib.sha256(self.scope.encode()).hexdigest()
        self._base = _state_base()

    def _open_dir(self) -> int:
        try:
            self._base.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self._base, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise DailyStatusError(f"cannot open state home: {exc}") from exc
        try:
            for name, private in ((APP_DIR, False), (STORE_DIR, True)):
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError as exc:
                    raise DailyStatusError(f"unsafe state directory {name!r}: {exc}") from exc
                os.close(fd)
                fd = child
                try:
                    _check_owned(os.fstat(fd), f"state directory {name!r}", stat.S_IFDIR, private)
                except Exception as exc:
                    raise DailyStatusError(str(exc)) from exc
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def _state(self, write: bool = True) -> Iterator[dict[str, Any]]:
        dfd = self._open_dir()
        try:
            lfd = os.open(f"{self._name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                state = self._load(dfd)
                before = json.dumps(state, sort_keys=True)
                yield state
                if write and json.dumps(state, sort_keys=True) != before:
                    self._save(dfd, state)
            finally:
                os.close(lfd)
        finally:
            os.close(dfd)

    def _load(self, dfd: int) -> dict[str, Any]:
        try:
            fd = os.open(f"{self._name}.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            return {"version": VERSION, "scope": self.scope, "items": [], "seen": [], "docs": {},
                    "known": [], "last_refresh": 0.0, "claim": None, "held": False}
        try:
            try:
                _check_owned(os.fstat(fd), "state file", stat.S_IFREG, True)
            except Exception as exc:
                raise DailyStatusError(str(exc)) from exc
            with os.fdopen(fd, "rb", closefd=False) as fh:
                raw = fh.read()
        finally:
            os.close(fd)
        try:
            state = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DailyStatusError(f"malformed daily state: {exc}") from exc
        self._validate(state)
        return state

    def _validate(self, state: Any) -> None:
        def bad(why: str) -> DailyStatusError:
            return DailyStatusError(f"malformed daily state: {why}")

        if not isinstance(state, dict) or set(state) != TOP_KEYS:
            raise bad("unexpected top-level shape")
        if state["version"] != VERSION or state["scope"] != self.scope:
            raise bad("version or scope does not match")
        if not isinstance(state["items"], list) or any(_valid_item(i) for i in state["items"]):
            raise bad("items")
        if not isinstance(state["seen"], list) or not all(isinstance(s, str) for s in state["seen"]):
            raise bad("seen")
        docs = state["docs"]
        if not isinstance(docs, dict) or not all(DATE_RE.match(k) and isinstance(v, str) and DOC_ID_RE.match(v) for k, v in docs.items()):
            raise bad("docs")
        if not isinstance(state["known"], list) or not all(isinstance(d, str) and DATE_RE.match(d) for d in state["known"]):
            raise bad("known")
        if not isinstance(state["last_refresh"], (int, float)) or not isinstance(state["held"], bool):
            raise bad("last_refresh or held")
        claim = state["claim"]
        if claim is not None and not (isinstance(claim, dict) and set(claim) == {"session", "at"}
                                      and isinstance(claim["session"], str) and isinstance(claim["at"], (int, float))):
            raise bad("claim")

    def _save(self, dfd: int, state: dict[str, Any]) -> None:
        state["seen"] = state["seen"][-KEEP_LIMIT:]
        state["known"] = sorted(state["known"])[-KEEP_LIMIT:]
        for date in sorted(state["docs"])[:-KEEP_LIMIT]:
            del state["docs"][date]
        self._validate(state)
        data = json.dumps(state, ensure_ascii=False, indent=1).encode()
        tmp = f"{self._name}.json.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, f"{self._name}.json", src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except FileNotFoundError:
                pass
            raise
        os.fsync(dfd)

    # Queue ----------------------------------------------------------------

    def add(self, item: dict[str, str]) -> bool:
        """Queue an item once. Returns False when it is already pending or delivered."""
        why = _valid_item(item)
        if why:
            raise ValueError(why)
        item = {k: redact(v) for k, v in item.items()}
        key = _item_key(item)
        with self._state() as state:
            if key in state["seen"] or any(_item_key(i) == key for i in state["items"]):
                return False
            state["items"].append(item)
            return True

    def due(self, now: float, session: str | None = None) -> dict[str, Any]:
        with self._state(write=False) as state:
            return self._plan(state, now, session)

    def _plan(self, state: dict[str, Any], now: float, session: str | None) -> dict[str, Any]:
        dates = sorted({i["date"] for i in state["items"]})
        plan = {"world": self.world, "status_path": self.status_path, "due": False, "reason": "",
                "dates": dates, "docs": {d: state["docs"][d] for d in dates if d in state["docs"]},
                "next_at": None, "held": state["held"]}
        claim = state["claim"]
        mine = session is not None and claim is not None and claim["session"] == _digest("session", session)
        if not dates:
            plan["reason"] = "nothing pending"
        elif state["held"]:
            plan["reason"] = "held after a denied write; ask before resuming"
        elif claim and not mine and now - claim["at"] < CLAIM_SECONDS:
            plan["reason"] = "another session is refreshing it"
            plan["next_at"] = claim["at"] + CLAIM_SECONDS
        elif any(d not in state["known"] for d in dates):
            plan["due"], plan["reason"] = True, "first update for a date"
        elif now - state["last_refresh"] >= interval_seconds():
            plan["due"], plan["reason"] = True, "interval elapsed"
        else:
            plan["reason"] = "refreshed recently"
            plan["next_at"] = state["last_refresh"] + interval_seconds()
        return plan

    def begin(self, session: str, now: float) -> dict[str, Any]:
        """Claim the refresh for one session when it is due. Other sessions wait for the claim."""
        with self._state() as state:
            plan = self._plan(state, now, session)
            if plan["due"]:
                state["claim"] = {"session": _digest("session", session), "at": now}
            return plan

    def pending(self, date: str) -> list[dict[str, str]]:
        with self._state(write=False) as state:
            return [dict(i) for i in state["items"] if i["date"] == date]

    def bind(self, date: str, doc: str) -> None:
        if not DATE_RE.match(date) or not DOC_ID_RE.match(doc):
            raise ValueError("bind needs a YYYY-MM-DD date and an Outline document id")
        with self._state() as state:
            old = state["docs"].get(date)
            if old not in (None, doc):
                raise ValueError(f"{date} is already bound to another document; resolve it by hand")
            state["docs"][date] = doc

    def observe(self, doc_id: str, title: str, text: str, now: float) -> list[dict[str, str]]:
        """Confirm the items a fetch of the bound document holds. Returns the confirmed items."""
        with self._state() as state:
            date = next((d for d, i in state["docs"].items() if i == doc_id), None)
            if date is None or title.strip() != date:
                return []
            done = confirmed(text, [i for i in state["items"] if i["date"] == date])
            if not done:
                return []
            keys = {_item_key(i) for i in done}
            state["items"] = [i for i in state["items"] if _item_key(i) not in keys]
            state["seen"].extend(sorted(keys))
            if date not in state["known"]:
                state["known"].append(date)
            state["last_refresh"] = now
            if not state["items"]:
                state["claim"] = None
            return done

    def hold(self, held: bool) -> None:
        with self._state() as state:
            state["held"] = held
            state["claim"] = None


# CLI --------------------------------------------------------------------------


def identity(cwd: str | None = None) -> dict[str, Any]:
    result = subprocess.run(["bash", str(HERE / "resolve-context.sh")], cwd=cwd,
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def store_for(ident: dict[str, Any]) -> DailyStore | None:
    if ident.get("ignored") or ident.get("config_error") or not ident.get("status_path"):
        return None
    return DailyStore(ident["world"], ident["status_path"])


def cue(plan: dict[str, Any]) -> str | None:
    if not plan["due"]:
        return None
    return (f"Daily status for world {plan['world']} is due ({plan['reason']}; dates {', '.join(plan['dates'])}). "
            'After the current step, run the worklog-persist skill\'s "Daily world status" step: '
            'bash "${CLAUDE_PLUGIN_ROOT}/scripts/daily-status.sh" begin SESSION.')


def main() -> None:
    from stop_guard import is_unattended

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verb", choices=("add", "due", "begin", "render", "bind", "confirm", "hold", "resume"))
    parser.add_argument("session", nargs="?")
    parser.add_argument("--date")
    parser.add_argument("--doc")
    args = parser.parse_args()
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "worklog-persist"
    if os.environ.get("WORKLOG_HOOK_OFF") == "1" or (state_home / "off").exists() or is_unattended():
        parser.error("daily status is off or unattended")
    store = store_for(identity())
    if store is None:
        parser.error("no daily status for an ignored or unresolved repo; check the resolver")
    now = time.time()
    if args.verb in ("begin", "due") and args.session and not SESSION_RE.fullmatch(args.session):
        parser.error("invalid session id")
    if args.verb == "add":
        result: Any = {"added": store.add(json.load(sys.stdin))}
        result["plan"] = store.due(now, args.session)
    elif args.verb == "due":
        result = store.due(now, args.session)
    elif args.verb == "begin":
        if not args.session:
            parser.error("begin needs the hook session ID")
        result = store.begin(args.session, now)
    elif args.verb == "render":
        if not args.date or not DATE_RE.match(args.date):
            parser.error("render needs --date YYYY-MM-DD")
        body = json.load(sys.stdin).get("body", "")
        if not isinstance(body, str):
            parser.error("stdin must be {\"body\": <fetched markdown or empty>}")
        result = render(body, store.world, args.date, store.pending(args.date))
    elif args.verb == "bind":
        store.bind(args.date or "", args.doc or "")
        result = {"bound": {args.date: args.doc}}
    elif args.verb == "confirm":
        doc = json.load(sys.stdin)
        result = {"confirmed": store.observe(doc["id"], doc["title"], doc["text"], now),
                  "plan": store.due(now, args.session)}
    else:
        store.hold(args.verb == "hold")
        result = store.due(now, args.session)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, LookupError, KeyError, DailyStatusError, subprocess.SubprocessError) as exc:
        sys.exit(f"Daily status not updated: {exc}")
