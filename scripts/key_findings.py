#!/usr/bin/env python3
"""Plan one write to a key-findings Markdown body. Offline: reads JSON on stdin, prints JSON.

Input:  {"body": str, "finding": {topic, scope, status, date, claim, verified_against, evidence, reason?}}
Output: {"action": "append", "text"} | {"action": "patch", "findText", "text"} | {"action": "noop", "reason"}
Refusal: exit 2 with {"action": "refuse", "error", "message"}; messages name fields, never their values.

A managed entry is a plain `## <topic> / <scope>` heading, then a fixed list:
Status, Date, Claim, Verified against, Evidence, then zero or more History lines.
Reading accepts Outline's stored form (`* ` or `- ` markers, blank lines between rows,
`<url>` autolink evidence);
writing emits `- ` rows. findText spans the heading through the last managed row, exactly.
"""
from __future__ import annotations

import datetime
import json
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from redact import redact  # noqa: E402

SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TOKEN = re.compile(r"[A-Za-z0-9._:/@+-]{1,120}")
COMMIT_PATH = re.compile(r"[0-9a-f]{7,40}:(?!/)[A-Za-z0-9._/-]+(?:::[A-Za-z0-9_.()-]+)?")
# Canonical evidence URL: lowercase host, no credentials, no query, nothing that breaks a Markdown link.
HTTPS = re.compile(r"https://[a-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~+,;=:@%/#-]*)?")
# Characters Outline may reinterpret as markup; plain prose does not need them.
MARKUP = set("`*[]<>|\\")
FIELDS = {"topic", "scope", "status", "date", "claim", "verified_against", "evidence", "reason"}
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
ITEM = re.compile(r"[-*+] (.*)")
CODE = re.compile(r"`([^`]+)`")
LINK = re.compile(r"\[([^\]]+)\]\(([^()\s]+)\)")
AUTOLINK = re.compile(r"<([^<>\s]+)>")
ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


class Refusal(Exception):
    def __init__(self, error: str, message: str):
        super().__init__(message)
        self.error, self.message = error, message


def _text(value, name: str, limit: int = 500) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refusal("invalid_field", f"{name} must be a non-empty string")
    if len(value) > limit or value != value.strip():
        raise Refusal("invalid_field", f"{name} is too long or has edge whitespace")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value) or MARKUP & set(value):
        raise Refusal("unsafe_field", f"{name} has control, line-break or markup characters")
    if redact(value) != value:
        raise Refusal("unsafe_field", f"{name} looks like it contains a secret")
    return value


def validate(finding) -> dict:
    if not isinstance(finding, dict) or set(finding) - FIELDS:
        raise Refusal("invalid_field", "finding must be an object with only the documented keys")
    f = {k: _text(finding.get(k), k) for k in FIELDS - {"reason"}}
    if "reason" in finding:
        f["reason"] = _text(finding["reason"], "reason")
    for key in ("topic", "scope"):
        if not SLUG.fullmatch(f[key]):
            raise Refusal("invalid_field", f"{key} must be a lowercase kebab slug")
    if f["status"] not in ("current", "superseded"):
        raise Refusal("invalid_field", "status must be current or superseded")
    try:
        if not DATE.fullmatch(f["date"]):
            raise ValueError
        datetime.date.fromisoformat(f["date"])
    except ValueError:
        raise Refusal("invalid_field", "date must be a real YYYY-MM-DD date") from None
    if not TOKEN.fullmatch(f["verified_against"]):
        raise Refusal("invalid_field", "verified_against must be a commit, tag or version token")
    ev = f["evidence"]
    path = ev.partition(":")[2].split("::")[0]
    if not (HTTPS.fullmatch(ev) or (COMMIT_PATH.fullmatch(ev) and ".." not in path.split("/"))):
        raise Refusal("invalid_field", "evidence must be an https URL or <commit>:<path>[::symbol]")
    return f


def render(e: dict, history: list[str]) -> str:
    lines = [
        f"## {e['topic']} / {e['scope']}", "",
        f"- Status: {e['status']}", f"- Date: {e['date']}", f"- Claim: {e['claim']}",
        f"- Verified against: `{e['verified_against']}`", f"- Evidence: {_evidence(e['evidence'])}",
    ]
    return "\n".join(lines + [f"- History: {h}" for h in history])


def _evidence(ev: str) -> str:
    return f"[{ev}]({ev})" if ev.startswith("https://") else f"`{ev}`"


def _unescape(s: str) -> str:
    return ESCAPE.sub(r"\1", s)


def _headings(lines: list[str], topic: str, scope: str) -> list[int]:
    """Indexes of key headings outside fenced code. A fence closes only on the same marker, at least as long."""
    loose = re.compile(rf"#{{1,6}}\s+{re.escape(topic)}\s*/\s*{re.escape(scope)}\s*", re.IGNORECASE)
    starts, fence = [], None
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        m = FENCE.fullmatch(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                fence = None
        elif m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
        elif loose.fullmatch(_unescape(line).strip()):
            if line != f"## {topic} / {scope}":
                raise Refusal("malformed_entry", "a heading for this key is not in the managed form")
            starts.append(i)
    if fence:
        raise Refusal("unbalanced_fence", "body has an unclosed code fence")
    return starts


def find_entry(body: str, topic: str, scope: str):
    """Return (findText, parsed entry, history) for the managed entry, or None. Refuses anything unclear."""
    lines = body.splitlines(keepends=True)
    starts = _headings(lines, topic, scope)
    if not starts:
        return None
    if len(starts) > 1:
        raise Refusal("ambiguous_entry", "more than one entry has this key")
    i = end = starts[0]
    items = []
    for j in range(i + 1, len(lines)):
        line = lines[j].rstrip("\r\n")
        if not line.strip():
            continue
        m = ITEM.fullmatch(line)
        if not m:
            break
        items.append(m.group(1))
        end = j
    find_text = "".join(lines[i:end + 1]).rstrip("\r\n")
    if redact(find_text) != find_text:
        raise Refusal("unsafe_entry", "recorded entry contains a secret-shaped value; clean it by hand first")
    labels = ["Status", "Date", "Claim", "Verified against", "Evidence"]
    if len(items) < 5 or any(not items[n].startswith(f"{label}: ") for n, label in enumerate(labels)):
        raise Refusal("malformed_entry", "entry fields are missing or out of order")
    values = [items[n][len(label) + 2:] for n, label in enumerate(labels)]
    history = items[5:]
    if any(not h.startswith("History: ") for h in history):
        raise Refusal("malformed_entry", "entry has an unexpected list line")
    status, date, claim, va, ev = values
    va_m, code_m, link_m = CODE.fullmatch(va), CODE.fullmatch(ev), LINK.fullmatch(ev)
    auto_m = AUTOLINK.fullmatch(ev)
    if link_m and _unescape(link_m.group(1)) == link_m.group(2):
        evidence = link_m.group(2)
    elif auto_m and HTTPS.fullmatch(auto_m.group(1)):
        # Outline stores [url](url) as the autolink <url>.
        evidence = auto_m.group(1)
    elif code_m:
        evidence = code_m.group(1)
    else:
        evidence = None
    if status not in ("current", "superseded") or not DATE.fullmatch(date) or not va_m or not evidence:
        raise Refusal("malformed_entry", "entry field values are not in the managed form")
    if body.count(find_text) != 1:
        raise Refusal("ambiguous_entry", "entry text is not unique in the body")
    entry = {"topic": topic, "scope": scope, "status": status, "date": date, "claim": _unescape(claim),
             "verified_against": va_m.group(1), "evidence": evidence}
    return find_text, entry, [h[len("History: "):] for h in history]


def plan(body, finding) -> dict:
    if not isinstance(body, str):
        raise Refusal("invalid_input", "body must be a string")
    f = validate(finding)
    found = find_entry(body, f["topic"], f["scope"])
    if found is None:
        if f["status"] == "superseded":
            raise Refusal("superseded_without_entry", "cannot create an entry that is already superseded")
        sep = "" if not body or body.endswith("\n\n") else ("\n" if body.endswith("\n") else "\n\n")
        return {"action": "append", "text": sep + render(f, []) + "\n"}
    find_text, old, history = found
    # A newer verified_against alone is churn: the claim and its evidence still apply.
    keys = ("status", "claim", "evidence")
    reason = f.get("reason")
    if f["status"] == "current" and all(old[k] == f[k] for k in keys):
        return {"action": "noop", "reason": "entry already records this finding"}
    if f["date"] < old["date"]:
        raise Refusal("stale_date", "finding is older than the recorded entry")
    previous = (f"previous {old['status']} claim \"{old['claim']}\", verified against "
                f"`{old['verified_against']}`, evidence `{old['evidence']}`")
    if f["status"] == "superseded":
        if old["claim"] != f["claim"]:
            raise Refusal("claim_mismatch", "supersession must name the recorded claim")
        if not reason:
            raise Refusal("reason_required", "supersession requires a reason")
        proof = f"superseded, evidence `{f['evidence']}` verified against `{f['verified_against']}`; reason: "
        if old["status"] == "superseded":
            prefix = f"{old['date']} {proof}"
            if not history or not history[-1].startswith(prefix) or _unescape(history[-1][len(prefix):]) != reason:
                raise Refusal("supersession_conflict", "recorded supersession does not confirm the requested proof")
            return {"action": "noop", "reason": "supersession and its proof already recorded"}
        new = {**old, "status": "superseded", "date": f["date"]}
        note = f"{f['date']} {proof}{reason}"
    elif old["status"] == "superseded" or old["claim"] != f["claim"]:
        if not reason:
            raise Refusal("reason_required", "changing or reinstating a claim requires a reason")
        verb = "reinstated" if old["status"] == "superseded" else "corrected"
        new, note = f, f"{f['date']} {verb}; {previous}; reason: {reason}"
    else:
        new, note = f, f"{f['date']} re-verified; {previous}" + (f"; reason: {reason}" if reason else "")
    return {"action": "patch", "findText": find_text, "text": render(new, history + [note])}


def main() -> int:
    try:
        try:
            data = json.load(sys.stdin)
        except ValueError:
            raise Refusal("invalid_input", "stdin must be JSON") from None
        if not isinstance(data, dict):
            raise Refusal("invalid_input", "stdin must be a JSON object")
        out = plan(data.get("body"), data.get("finding"))
    except Refusal as r:
        print(json.dumps({"action": "refuse", "error": r.error, "message": r.message}))
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
