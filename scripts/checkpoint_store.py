#!/usr/bin/env python3
"""Durable pending-checkpoint store for one resolver scope.

The store never talks to Outline. A caller stages a checkpoint, writes it with the
normal MCP tools using `entries()`, then feeds each trusted fetch result to
`observe()`. An entry is removed only after both writes are confirmed from fetched
content: the child history document under the record, and the record itself.

State lives in `$XDG_STATE_HOME/worklog-persist/checkpoints/<sha256(scope)>.json`,
private to the user, replaced atomically under an exclusive `flock`. Bodies and
section values are redacted before they reach disk. Observed documents are only
compared, never stored, except a confirmed child's id and url. Session bindings
store a hash of the session id and a validated record id.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from redact import redact  # noqa: E402

VERSION = 2
CHECKPOINTS_SECTION = "Checkpoints"
# Status and the Tasks row are a separate ordered protocol, never a snapshot merge.
SNAPSHOT_SECTIONS = {"Objective", "Decisions", "Verified facts", "Blockers", "Next action"}
APP_DIR = "worklog-persist"
STORE_DIR = "checkpoints"
STATE_SUBDIRS = (APP_DIR, STORE_DIR)
KEEP_LIMIT = 500
LOCK_OPEN_ATTEMPTS = 20

DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
TITLE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \S")
# Outline keeps `_` from a title in the slug, e.g. /doc/fix-agents_wait-kills-gbXnJEk2Yb.
DOC_PATH_RE = re.compile(r"^/doc/[A-Za-z0-9][A-Za-z0-9_-]{0,255}$")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
FENCE_RE = re.compile(r"^[ \t]{0,3}(```|~~~)")
INLINE_CODE_RE = re.compile(r"(`+)[^`]*?\1")
MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\(\s*<?([^\s<>()]+)>?(?:\s+\"[^\"\n]*\")?\s*\)")

TOP_KEYS = {"version", "scope", "entries", "delivered", "bindings"}
ENTRY_KEYS = {"record", "title", "body", "sections", "child", "url", "held", "index", "record_confirmed"}
INDEX_KEYS = {"id", "line"}
BULLET_RE = re.compile(r"^[*+] ")
UNDERSCORE_STRONG_RE = re.compile(r"__(\S(?:.*?\S)?)__")


class CheckpointStoreError(RuntimeError):
    """State is unsafe, unreadable or malformed. Nothing was written."""


class CheckpointConflict(ValueError):
    """The same record and title were already staged or delivered with other content."""


# Markdown helpers ---------------------------------------------------------


HOME_PREFIX = re.compile(r"(?<![^\s(])\\?~/")
BLOCK_FENCE = re.compile(r"^( *)(`{3,}|~{3,})(.*)$")


def _prose_home_paths(text: str) -> str:
    """Fold only a home-directory prefix in unambiguous, unindented prose."""
    if r"\~/" not in text or "<" in text or "$$" in text:
        return text  # Raw HTML and math can carry literal text across paragraphs.
    paragraphs = text.split("\n\n")
    fence = ""
    for i, paragraph in enumerate(paragraphs):
        literal = bool(fence)
        for line in paragraph.split("\n"):
            match = BLOCK_FENCE.match(line)
            if match:
                indent, marker, tail = match.groups()
                if indent or (not fence and marker[0] == "`" and "`" in tail):
                    return text  # Uncertain fence boundary. Compare literally.
                literal = True
                if not fence:
                    fence = marker
                elif marker.startswith(fence) and not tail.strip():
                    fence = ""
        # Link destinations can continue on the next line, but not across a blank
        # paragraph. Never rewrite a partially parsed span.
        if not literal and not re.search(r"(?m)^[ \t]|[\[\]]", paragraph):
            folded = _outside_code_spans(paragraph, lambda s: HOME_PREFIX.sub("~/", s))
            prose = INLINE_CODE_RE.sub("", paragraph)
            if folded is not None and "~" not in HOME_PREFIX.sub("", prose):
                paragraphs[i] = folded
    return "\n\n".join(paragraphs)


def _outside_code_spans(paragraph: str, fold: Callable[[str], str]) -> str | None:
    """Apply `fold` to the text between same-line code spans; None when a span may cross lines.

    Outline escapes `~/` in prose but not inside a code span, so both sides must keep the span literal.
    """
    out: list[str] = []
    for line in paragraph.split("\n"):
        pieces, last = [], 0
        for m in INLINE_CODE_RE.finditer(line):
            pieces += [fold(line[last : m.start()]), m.group(0)]
            last = m.end()
        tail = line[last:]
        if "`" in tail:
            return None
        out.append("".join(pieces) + fold(tail))
    return "\n".join(out)


def _normalize(text: str) -> str:
    """Compare whitespace, Outline's escaped home prefix and its list markers in prose."""
    out: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.rstrip()
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return _prose_lists(_prose_home_paths("\n".join(out)))


LIST_MARKER = re.compile(r"^( {0,3})[-+*]( +)(?=\S)")
# Only an ordered list that starts at 1 may interrupt a paragraph (CommonMark).
ORDERED_START = re.compile(r"^ {0,3}1[.)] +\S")
LIST_ITEM = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)]) +\S")
# Lines that would start another block rather than continue an item lazily.
NOT_LAZY = re.compile(r"^(?:#|>|\||[-*_]{3,}\s*$|=+\s*$)")
ESCAPED_STAR = re.compile(r"(?<!\\)\\\*")
# CommonMark HTML blocks that can hold literal text: comments, declarations and
# known block tags. A prose placeholder such as `<class>` is none of these.
RAW_HTML = re.compile(
    r"<(?:!|\?|/?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    r"details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|"
    r"header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|"
    r"pre|script|search|section|style|summary|table|tbody|td|textarea|tfoot|th|thead|title|tr|track|ul)"
    r"(?=[\s/>]|$))",
    re.IGNORECASE,
)
LONE_TAG = re.compile(r"^ {0,3}</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>\s*$")


AUTOLINK = re.compile(r"<[A-Za-z][A-Za-z0-9.+-]{1,31}:[^\s<>]*>")
LINK_REF_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:")


def _closing_backticks(line: str, start: int, size: int) -> int:
    """Index of the next backtick run of exactly `size` at or after `start`, or -1 (CommonMark)."""
    for m in re.finditer(r"`+", line[start:]):
        if len(m.group(0)) == size:
            return start + m.start()
    return -1


def _closing_paren(line: str, start: int) -> int:
    """Index of the `)` that closes a link destination starting at `start`, or -1."""
    if line.startswith("<", start):
        start = line.find(">", start)
        if start < 0:
            return -1
    depth, i = 1, start
    while i < len(line):
        if line[i] == "\\":
            i += 1
        elif line[i] == "(":
            depth += 1
        elif line[i] == ")":
            depth -= 1
            if not depth:
                return i
        i += 1
    return -1


def _unescape_prose_stars(text: str) -> str:
    """Fold Outline's `\\*` in prose; code spans, link destinations and autolinks stay byte for byte.

    A code span can continue on the next line, so an unmatched or escaped backtick, an
    unclosed or titled destination or a link definition leaves the whole text literal.
    """
    out: list[str] = []
    for line in text.split("\n"):
        if "\\`" in line or LINK_REF_DEF.match(line):
            return text
        pieces: list[str] = []
        prose = i = 0
        while i < len(line):
            if line[i] == "`":
                size = len(line) - i - len(line[i:].lstrip("`"))
                close = _closing_backticks(line, i + size, size)
                if close < 0:
                    return text
                start, end = i, close + size
            elif line.startswith("](", i):
                start = i + 2
                end = _closing_paren(line, start)
                if end < 0 or any(c.isspace() for c in line[start:end]):
                    return text
            elif (m := AUTOLINK.match(line, i)) is not None:
                start, end = i, m.end()
            else:
                i += 1
                continue
            pieces += [ESCAPED_STAR.sub("*", line[prose:start]), line[start:end]]
            prose = i = end
        out.append("".join(pieces) + ESCAPED_STAR.sub("*", line[prose:]))
    return "\n".join(out)


def _fold_list_lines(lines: list[str]) -> str:
    folded = "\n".join(LIST_MARKER.sub(r"\1*\2", line) for line in lines)
    return _unescape_prose_stars(folded)


def _join_lazy_lines(lines: list[str]) -> list[str]:
    """Join a list item's unindented continuation line to it with a space, as Outline renders it."""
    if not lines or not LIST_ITEM.match(lines[0]):
        return lines
    out: list[str] = []
    for line in lines:
        if out and line and not line[0].isspace() and not LIST_ITEM.match(line) and not NOT_LAZY.match(line):
            out[-1] = f"{out[-1]} {line}"
        else:
            out.append(line)
    return out


def _prose_lists(text: str) -> str:
    """Fold Outline's `*` list marker, its `\\*` escape and its blank line before a list, outside code and links."""
    if "$$" in text or RAW_HTML.search(text):
        return text  # Raw HTML and math can carry literal text across paragraphs.
    paragraphs = text.split("\n\n")
    fence = ""
    for i, paragraph in enumerate(paragraphs):
        lines = paragraph.split("\n")
        literal = bool(fence)
        for line in lines:
            match = BLOCK_FENCE.match(line)
            if match:
                indent, marker, tail = match.groups()
                if indent or (not fence and marker[0] == "`" and "`" in tail):
                    return text  # Uncertain fence boundary. Compare literally.
                literal = True
                if not fence:
                    fence = marker
                elif marker.startswith(fence) and not tail.strip():
                    fence = ""
        # A 4-space or tab indent may be a code block and a lone tag line starts an
        # HTML block, so the paragraph stays literal.
        if literal or any(line.startswith(("    ", "\t")) or LONE_TAG.match(line) for line in lines):
            continue
        # A bullet list may interrupt a paragraph; Outline adds a blank line there.
        # Headings are not paragraphs, so a heading-then-list break stays significant.
        start = next((j for j, line in enumerate(lines) if LIST_MARKER.match(line) or (j and ORDERED_START.match(line))), 0)
        if any(HEADING_RE.match(line) for line in lines[:start]):
            start = 0
        parts = [lines[:start], _join_lazy_lines(lines[start:])] if start else [_join_lazy_lines(lines)]
        paragraphs[i] = "\n\n".join(_fold_list_lines(part) for part in parts)
    return "\n\n".join(paragraphs)


def _sections(text: str) -> dict[str, list[str]]:
    """Map heading text to the normalized bodies under every heading with that text."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heads: list[tuple[int, int, str]] = []
    fence = False
    for i, line in enumerate(lines):
        if FENCE_RE.match(line):
            fence = not fence
            continue
        m = None if fence else HEADING_RE.match(line)
        if m:
            heads.append((i, len(m.group(1)), m.group(2).strip()))
    found: dict[str, list[str]] = {}
    for n, (i, level, name) in enumerate(heads):
        end = next((j for j, lvl, _ in heads[n + 1 :] if lvl <= level), len(lines))
        found.setdefault(name, []).append(_normalize("\n".join(lines[i + 1 : end])))
    return found


def _link_targets(markdown: str) -> set[str]:
    """Targets of real `[text](target)` links, outside code fences and code spans."""
    kept: list[str] = []
    fence = False
    for line in markdown.split("\n"):
        if FENCE_RE.match(line):
            fence = not fence
            continue
        if not fence:
            kept.append(INLINE_CODE_RE.sub("", line))
    return set(MD_LINK_RE.findall("\n".join(kept)))


def _safe_doc_url(url: str) -> bool:
    """An absolute https Outline document link with no credentials, query or fragment."""
    if len(url) > 2048 or not url.isprintable() or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port  # raises on a malformed port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
        and bool(DOC_PATH_RE.match(parts.path))
    )


def _index_row(line: str) -> str:
    """Outline's equivalent spellings of one row: `*`/`+` bullets, `__strong__`, trailing spaces."""
    row = UNDERSCORE_STRONG_RE.sub(r"**\1**", BULLET_RE.sub("- ", line.rstrip()))
    return re.sub(r"^(- )\*\*\[([^][*]+)\]\(([^()\s]+)\)\*\* ", r"\1[**\2**](\3) ", row)


def _index_rows(text: str) -> list[str]:
    rows: list[str] = []
    fence = False
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if FENCE_RE.match(line):
            fence = not fence
        elif not fence:
            rows.append(_index_row(line))
    return rows


def _valid_index(index: Any) -> bool:
    return (
        isinstance(index, dict)
        and set(index) == INDEX_KEYS
        and isinstance(index["id"], str)
        and bool(DOC_ID_RE.match(index["id"]))
        and isinstance(index["line"], str)
        and bool(index["line"].strip())
        and index["line"].isprintable()
    )


def _intent(record: str, title: str, body: str, sections: dict[str, str], index: dict[str, str] | None) -> str:
    # Without an index the digest is the one earlier states stored, so they stay valid.
    if index is None:
        return _digest(record, title, body, sections)
    return _digest(record, title, body, sections, index)


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# Storage helpers ----------------------------------------------------------


def _state_base() -> Path:
    raw = os.environ.get("XDG_STATE_HOME") or ""
    base = Path(raw) if raw else Path.home() / ".local" / "state"
    if not base.is_absolute():
        raise CheckpointStoreError(f"state home is not absolute: {base}")
    return base


def _check_owned(st: os.stat_result, what: str, kind: int, private: bool) -> None:
    if stat.S_IFMT(st.st_mode) != kind:
        raise CheckpointStoreError(f"{what} is not a regular {'directory' if kind == stat.S_IFDIR else 'file'}")
    if st.st_uid != os.geteuid():
        raise CheckpointStoreError(f"{what} is not owned by the current user")
    mode = st.st_mode & 0o777
    if private and mode & 0o077:
        raise CheckpointStoreError(f"{what} is accessible by group or others (mode {oct(mode)})")
    if not private and mode & 0o022:
        raise CheckpointStoreError(f"{what} is writable by group or others (mode {oct(mode)})")


class CheckpointStore:
    def __init__(self, scope: str) -> None:
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError("scope must be a non-empty string")
        self.scope = scope
        self._name = hashlib.sha256(scope.encode()).hexdigest()
        self._base = _state_base()

    # Storage ------------------------------------------------------------

    def _open_dir(self) -> int:
        """Open the store dir. Below the state home no symlink is followed.

        `worklog-persist/` is shared with scripts that create it under the default
        umask, so it only has to be owned and not writable by others;
        `checkpoints/` must be private.
        """
        try:
            self._base.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self._base, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise CheckpointStoreError(f"cannot open state home: {exc}") from exc
        try:
            for name, private in ((APP_DIR, False), (STORE_DIR, True)):
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError as exc:
                    raise CheckpointStoreError(f"unsafe state directory {name!r}: {exc}") from exc
                os.close(fd)
                fd = child
                _check_owned(os.fstat(fd), f"state directory {name!r}", stat.S_IFDIR, private)
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def _locked(self) -> Iterator[int]:
        dfd = self._open_dir()
        try:
            # Darwin can fail a racing O_CREAT open with ENOENT; retry only that error.
            for attempt in range(LOCK_OPEN_ATTEMPTS):
                try:
                    lfd = os.open(f"{self._name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
                    break
                except FileNotFoundError as exc:
                    if attempt == LOCK_OPEN_ATTEMPTS - 1:
                        raise CheckpointStoreError(f"unsafe lock file: {exc}") from exc
                except OSError as exc:
                    raise CheckpointStoreError(f"unsafe lock file: {exc}") from exc
            try:
                _check_owned(os.fstat(lfd), "lock file", stat.S_IFREG, True)
                fcntl.flock(lfd, fcntl.LOCK_EX)
                yield dfd
            finally:
                os.close(lfd)
        finally:
            os.close(dfd)

    def _load(self, dfd: int) -> dict[str, Any]:
        try:
            fd = os.open(f"{self._name}.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            return {"version": VERSION, "scope": self.scope, "entries": [], "delivered": {}, "bindings": {}}
        except OSError as exc:
            raise CheckpointStoreError(f"unsafe state file: {exc}") from exc
        try:
            _check_owned(os.fstat(fd), "state file", stat.S_IFREG, True)
            with os.fdopen(fd, "rb", closefd=False) as fh:
                raw = fh.read()
        finally:
            os.close(fd)
        try:
            state = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CheckpointStoreError(f"malformed state file: {exc}") from exc
        self._validate(state)
        return state

    def _validate(self, state: Any) -> None:
        def bad(why: str) -> CheckpointStoreError:
            return CheckpointStoreError(f"malformed state file: {why}")

        def str_map(value: Any) -> bool:
            return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())

        if not isinstance(state, dict) or set(state) != TOP_KEYS:
            raise bad("unexpected top-level shape")
        if state["version"] != VERSION:
            raise bad(f"unsupported version {state['version']!r}")
        if state["scope"] != self.scope:
            raise bad("scope does not match this store")
        if not str_map(state["delivered"]):
            raise bad("delivered")
        if not str_map(state["bindings"]) or not all(DOC_ID_RE.match(v) for v in state["bindings"].values()):
            raise bad("bindings")
        if not isinstance(state["entries"], list):
            raise bad("entries")
        seen: set[tuple[str, str]] = set()
        for e in state["entries"]:
            if not isinstance(e, dict) or set(e) != ENTRY_KEYS:
                raise bad("entry keys")
            if not all(isinstance(e[k], str) for k in ("record", "title", "body")) or not str_map(e["sections"]):
                raise bad("entry fields")
            if not DOC_ID_RE.match(e["record"]) or not TITLE_RE.match(e["title"]):
                raise bad("entry record or title")
            if not isinstance(e["held"], bool):
                raise bad("entry held")
            if e["index"] is not None and not _valid_index(e["index"]):
                raise bad("entry index")
            if not isinstance(e["record_confirmed"], bool) or (e["record_confirmed"] and (e["index"] is None or e["child"] is None)):
                raise bad("entry record_confirmed")
            if (e["child"] is None) != (e["url"] is None):
                raise bad("entry child and url must be set together")
            if e["child"] is not None and not (
                isinstance(e["child"], str) and isinstance(e["url"], str) and DOC_ID_RE.match(e["child"]) and _safe_doc_url(e["url"])
            ):
                raise bad("entry child or url")
            if (e["record"], e["title"]) in seen:
                raise bad("duplicate entry key")
            seen.add((e["record"], e["title"]))

    def _save(self, dfd: int, state: dict[str, Any]) -> None:
        for key in ("delivered", "bindings"):
            while len(state[key]) > KEEP_LIMIT:
                state[key].pop(next(iter(state[key])))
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

    # Checkpoints --------------------------------------------------------

    def stage(
        self, record: str, title: str, body: str, sections: dict[str, str], index: dict[str, str] | None = None
    ) -> dict[str, Any] | None:
        """Add a pending checkpoint and return it (redacted).

        Staging the identical intent again returns the existing entry, or None when
        it was already delivered. Other content under the same record and title
        raises CheckpointConflict and changes nothing.

        `index` = {"id": Tasks parent id, "line": final task row} adds a third phase:
        the record must sit under that parent, then the parent must hold the row.
        """
        if index is not None and not _valid_index(index):
            raise ValueError("index must be {'id': Outline document id, 'line': one non-empty line}")
        if not isinstance(record, str) or not DOC_ID_RE.match(record):
            raise ValueError("record must be an Outline document id")
        if not isinstance(title, str) or not TITLE_RE.match(title) or title != title.strip() or not title.isprintable():
            raise ValueError("title must be one line '<YYYY-MM-DD> <short title>'")
        if not isinstance(body, str) or not isinstance(sections, dict):
            raise ValueError("body must be a string and sections a dict")
        for name, value in sections.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("section names and values must be strings")
            if not name.strip() or name != name.strip() or not name.isprintable() or name.startswith("#"):
                raise ValueError(f"invalid section name {name!r}")
            if name == CHECKPOINTS_SECTION:
                raise ValueError(f"{CHECKPOINTS_SECTION!r} is checked by link, not staged")
        if redact(title) != title or any(redact(k) != k for k in sections):
            raise ValueError("title and section names must not contain secrets")
        body = redact(body)
        clean = {k: redact(v) for k, v in sections.items()}
        if index is not None:
            index = {"id": index["id"], "line": redact(index["line"])}
        intent = _intent(record, title, body, clean, index)
        with self._locked() as dfd:
            state = self._load(dfd)
            for e in state["entries"]:
                if e["record"] == record and e["title"] == title:
                    if _intent(record, title, e["body"], e["sections"], e["index"]) != intent:
                        raise CheckpointConflict(f"{title!r} is already staged for this record with other content")
                    return self._public(e)
            done = state["delivered"].get(_digest(record, title))
            if done is not None:
                if done != intent:
                    raise CheckpointConflict(f"{title!r} was already delivered for this record with other content")
                return None
            entry = {"record": record, "title": title, "body": body, "sections": clean, "child": None, "url": None, "held": False, "index": index, "record_confirmed": False}
            state["entries"].append(entry)
            self._save(dfd, state)
            return self._public(entry)

    def entries(self, record: str | None = None) -> list[dict[str, Any]]:
        """Pending entries in staging order, optionally for one record."""
        with self._locked() as dfd:
            state = self._load(dfd)
        return [self._public(e) for e in state["entries"] if record is None or e["record"] == record]

    def hold(self, record: str, held: bool) -> dict[str, Any]:
        """Mark the oldest outstanding entry of a record as held (retry cues off) or not.

        Holding never confirms or removes anything; only `observe()` does that.
        """
        if not isinstance(held, bool):
            raise ValueError("held must be a bool")
        with self._locked() as dfd:
            state = self._load(dfd)
            oldest = next((e for e in state["entries"] if e["record"] == record), None)
            if oldest is None:
                raise LookupError("no outstanding checkpoint for this record")
            if oldest["held"] != held:
                oldest["held"] = held
                self._save(dfd, state)
            return self._public(oldest)

    def observe(self, doc: dict[str, Any]) -> str | None:
        """Confirm what a trusted fetch proves; return a content-free conflict or recovery notice.

        The fetched text is compared as returned. It is never redacted first, so a
        document holding a raw secret does not match its redacted intent.
        """
        if not isinstance(doc, dict):
            raise ValueError("doc must be a dict")
        for k in ("id", "title", "text", "url"):
            if not isinstance(doc.get(k), str):
                raise ValueError(f"doc.{k} must be a string")
        parent = doc.get("parentDocumentId")
        if parent is not None and not isinstance(parent, str):
            raise ValueError("doc.parentDocumentId must be a string or null")
        with self._locked() as dfd:
            state = self._load(dfd)
            child_changed, conflict = self._confirm_child(state, parent, doc)
            record_changed, notice = self._confirm_record(state, doc["id"], parent, doc["text"])
            index_changed = self._confirm_index(state, doc["id"], doc["text"])
            if child_changed or record_changed or index_changed:
                self._save(dfd, state)
            return conflict or notice

    def _confirm_child(self, state: dict[str, Any], parent: str | None, doc: dict[str, Any]) -> tuple[bool, str | None]:
        if parent is None or not DOC_ID_RE.match(doc["id"]) or not _safe_doc_url(doc["url"]):
            return False, None
        # A document already confirmed as one entry's child never confirms another.
        if any(e["child"] == doc["id"] for e in state["entries"]):
            return False, None
        for e in state["entries"]:
            if e["record"] == parent and e["title"] == doc["title"] and e["child"] is None:
                if _normalize(doc["text"]) != _normalize(e["body"]):
                    return False, "Checkpoint pending: fetched child body differs from staged history. Resolve the conflict; do not recreate the child."
                e["child"], e["url"] = doc["id"], doc["url"]
                return True, None
        return False, None

    def _confirm_record(
        self, state: dict[str, Any], record: str, parent: str | None, text: str
    ) -> tuple[bool, str | None]:
        pending = [e for e in state["entries"] if e["record"] == record]
        if not pending or not pending[0]["url"] or pending[0]["record_confirmed"]:
            return False, None
        oldest = pending[0]
        found = _sections(text)
        lists = found.get(CHECKPOINTS_SECTION, [])
        if len(lists) != 1:
            return False, None
        targets = _link_targets(lists[0])
        linked = oldest["url"] in targets or urlsplit(oldest["url"]).path in targets

        def matches(sections: dict[str, str]) -> bool:
            return all(found.get(k) == [_normalize(v)] for k, v in sections.items())

        notice = None
        if not matches(oldest["sections"]):
            # History is append-only, but later checkpoints can replace individual
            # sections. Require one coherent read-back, not a match per revision.
            if len(pending) < 2 or any(
                e["held"] or e["index"] is not None or not e["sections"].keys() <= SNAPSHOT_SECTIONS
                for e in pending
            ):
                return False, None
            current = {k: v for e in pending for k, v in e["sections"].items()}
            if not matches(current):
                return False, "Checkpoint pending: record differs from both queued states. Resolve the conflict; do not replay older sections."
            if not linked:
                return False, "Checkpoint pending: newer sections match. Add the oldest confirmed child link only, then fetch the record again."
            notice = "Checkpoint history and link confirmed. Newer queued sections superseded the old patch; do not replay it."
        if not linked:
            return False, None
        if oldest["index"] is not None:
            if parent != oldest["index"]["id"]:
                return False, None
            oldest["record_confirmed"] = True
            return True, None
        self._deliver(state, oldest)
        return True, notice

    def _confirm_index(self, state: dict[str, Any], doc_id: str, text: str) -> bool:
        rows: list[str] | None = None
        for record in dict.fromkeys(e["record"] for e in state["entries"]):
            oldest = next(e for e in state["entries"] if e["record"] == record)
            if not oldest["record_confirmed"] or oldest["index"]["id"] != doc_id:
                continue
            if rows is None:
                rows = _index_rows(text)
            if rows.count(_index_row(oldest["index"]["line"])) == 1:
                self._deliver(state, oldest)
                return True
        return False

    @staticmethod
    def _deliver(state: dict[str, Any], e: dict[str, Any]) -> None:
        key = _digest(e["record"], e["title"])
        state["delivered"][key] = _intent(e["record"], e["title"], e["body"], e["sections"], e["index"])
        state["entries"].remove(e)

    # Session binding ----------------------------------------------------

    def bind(self, session: str, record: str | None) -> None:
        """Bind a session to a record id, or clear it with None. Only a hash of the session is stored."""
        if not isinstance(session, str) or not session:
            raise ValueError("session must be a non-empty string")
        if record is not None and (not isinstance(record, str) or not DOC_ID_RE.match(record)):
            raise ValueError("record must be an Outline document id or None")
        key = _digest("session", session)
        with self._locked() as dfd:
            state = self._load(dfd)
            if state["bindings"].get(key) == record:
                return
            state["bindings"].pop(key, None)
            if record is not None:
                state["bindings"][key] = record
            self._save(dfd, state)

    def bound(self, session: str) -> str | None:
        """The record bound to a session in this scope, or None."""
        if not isinstance(session, str) or not session:
            raise ValueError("session must be a non-empty string")
        with self._locked() as dfd:
            state = self._load(dfd)
        return state["bindings"].get(_digest("session", session))

    @staticmethod
    def _public(e: dict[str, Any]) -> dict[str, Any]:
        return {**e, "sections": dict(e["sections"]), "index": dict(e["index"]) if e["index"] else None}
