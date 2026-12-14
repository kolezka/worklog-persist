"""Key-findings planner: one managed Markdown entry per (topic, scope), exercised via the real CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/key_findings.py"
SHA = "0bd970e"
URL = "https://example.com/runs/42"


def run(body, finding):
    payload = json.dumps({"body": body, "finding": finding})
    proc = subprocess.run([sys.executable, str(SCRIPT)], input=payload, capture_output=True, text=True)
    return proc.returncode, json.loads(proc.stdout), proc.stdout + proc.stderr


def plan(body, finding):
    code, out, raw = run(body, finding)
    assert code == 0, raw
    return out


def refuse(body, finding, error):
    code, out, raw = run(body, finding)
    assert code == 2, raw
    assert out["action"] == "refuse" and error in (None, out["error"]), raw
    return raw


def apply(body, out):
    if out["action"] == "append":
        return body + out["text"]
    if out["action"] == "patch":
        assert body.count(out["findText"]) == 1
        return body.replace(out["findText"], out["text"])
    assert out["action"] == "noop"
    return body


def finding(**over):
    base = {
        "topic": "stop-guard", "scope": "macos-host", "status": "current", "date": "2026-12-01",
        "claim": "The Stop hook blocks once per session_id.", "verified_against": SHA,
        "evidence": f"{SHA}:scripts/stop_guard.py::main",
    }
    base.update(over)
    return base


def test_append_creates_plain_heading_entry():
    out = plan("", finding())
    assert out["action"] == "append"
    assert out["text"].startswith("## stop-guard / macos-host\n")
    assert "- Status: current" in out["text"] and f"`{SHA}`" in out["text"]


def test_distinct_scopes_are_distinct_entries():
    body = apply("Intro text.", plan("Intro text.", finding()))
    out = plan(body, finding(scope="linux-ci", claim="Different on CI.", evidence=URL))
    assert out["action"] == "append"
    body2 = apply(body, out)
    assert body2.startswith(body)
    assert body2.count("## stop-guard / ") == 2


def test_retry_and_date_only_change_are_noop():
    body = apply("", plan("", finding()))
    assert plan(body, finding())["action"] == "noop"
    assert plan(body, finding(date="2026-12-09"))["action"] == "noop"


def test_claim_change_needs_reason_and_keeps_history():
    body = apply("", plan("", finding()))
    refuse(body, finding(date="2026-12-02", claim="The Stop hook never blocks."), "reason_required")
    out = plan(body, finding(date="2026-12-02", claim="The Stop hook never blocks.", reason="Re-read at HEAD."))
    assert out["action"] == "patch"
    new = apply(body, out)
    assert "- Claim: The Stop hook never blocks." in new
    history = [l for l in new.splitlines() if l.startswith("- History:")]
    assert len(history) == 1
    assert "The Stop hook blocks once per session_id." in history[0] and "Re-read at HEAD." in history[0]
    assert f"{SHA}:scripts/stop_guard.py::main" in history[0]
    assert plan(new, finding(date="2026-12-02", claim="The Stop hook never blocks.", reason="x"))["action"] == "noop"
    third = apply(new, plan(new, finding(date="2026-12-03", claim="Third.", reason="Again.")))
    history = [l for l in third.splitlines() if l.startswith("- History:")]
    assert len(history) == 2 and "The Stop hook blocks once per session_id." in history[0]


def test_reverification_updates_evidence_without_reason():
    body = apply("", plan("", finding()))
    assert plan(body, finding(date="2026-12-05", verified_against="e8394c3"))["action"] == "noop"
    out = plan(body, finding(date="2026-12-05", verified_against="e8394c3", evidence=URL))
    new = apply(body, out)
    assert f"- Evidence: [{URL}]({URL})" in new
    assert "re-verified" in new and f"{SHA}:scripts/stop_guard.py::main" in new


def test_supersession_preserves_original_evidence():
    body = apply("", plan("", finding()))
    sup = finding(status="superseded", date="2026-12-04", evidence=URL, verified_against="e8394c3")
    refuse(body, sup, "reason_required")
    new = apply(body, plan(body, {**sup, "reason": "Hook removed upstream."}))
    assert "- Status: superseded" in new
    assert "- Claim: The Stop hook blocks once per session_id." in new
    assert f"- Evidence: `{SHA}:scripts/stop_guard.py::main`" in new
    assert "Hook removed upstream." in new and URL in new
    assert plan(new, {**sup, "reason": "Hook removed upstream."})["action"] == "noop"
    refuse(new, finding(date="2026-12-06"), "reason_required")


def test_supersession_retry_requires_the_recorded_proof():
    body = apply("", plan("", finding()))
    candidate = finding(status="superseded", date="2026-12-03", verified_against="v2",
                        evidence=URL, reason="Verified on reader_v2.")
    stored = apply(body, plan(body, candidate))
    assert plan(stored.replace("reader_v2", "reader\\_v2"), candidate)["action"] == "noop"
    without_history = stored.split("\n- History:")[0]
    for incomplete in (without_history, stored.replace(URL, URL + "/other"),
                       stored.replace("Verified on reader_v2.", "A different reason.")):
        refuse(incomplete, candidate, "supersession_conflict")
    refuse(without_history, {**candidate, "evidence": finding()["evidence"]}, "supersession_conflict")


def test_retry_compares_evidence_code_spans_literally():
    body = apply("", plan("", finding()))
    candidate = finding(status="superseded", date="2026-12-03", verified_against="reader_v2",
                        evidence=URL + "/reader_v2", reason="Verified on reader_v2.")
    stored = apply(body, plan(body, candidate))
    for value in (candidate["evidence"], candidate["verified_against"]):
        refuse(stored.replace(f"`{value}`", "`" + value.replace("_", "\\_") + "`"),
               candidate, "supersession_conflict")


def test_indented_code_does_not_hide_a_managed_heading():
    entry = apply("", plan("", finding()))
    body = "    ```\n\n" + entry + "\n    ```\n"
    assert plan(body, finding())["action"] == "noop"


def test_refuses_creating_superseded_key():
    refuse("", finding(status="superseded", reason="gone"), "superseded_without_entry")


def test_patch_preserves_freeform_text_and_other_entries():
    head = "Intro *rich* text\n\n## Notes\n\nUser line.\n\n"
    other = "## stop-guard / linux-ci\n\n- Status: current\n- Date: 2026-11-01\n- Claim: Other.\n" \
            f"- Verified against: `{SHA}`\n- Evidence: `{URL}`\n\nTrailing freeform.\n"
    body = head + apply("", plan("", finding())) + "\n" + other
    new = apply(body, plan(body, finding(date="2026-12-02", claim="New.", reason="Fixed.")))
    assert new.startswith(head) and new.endswith(other)
    assert plan(new, finding(scope="linux-ci", claim="Other.", evidence=URL))["action"] == "noop"


def test_outline_escaped_claim_is_recognised():
    body = apply("", plan("", finding(claim="Uses session_id key.")))
    escaped = body.replace("session_id", "session\\_id")
    assert plan(escaped, finding(claim="Uses session_id key."))["action"] == "noop"


def test_ambiguous_and_malformed_entries_are_refused():
    entry = apply("", plan("", finding()))
    refuse(entry + "\n" + entry, finding(claim="x", reason="y"), "ambiguous_entry")
    other = apply("", plan("", finding(claim="Other claim.")))
    refuse(entry + "\n" + other, finding(claim="x", reason="y"), "ambiguous_entry")
    refuse(entry.replace("- Date: 2026-12-01\n", ""), finding(), "malformed_entry")
    refuse("### stop-guard / macos-host\n\ntext\n", finding(), "malformed_entry")
    refuse("## Stop-Guard / macos-host\n", finding(), "malformed_entry")


def test_heading_inside_code_fence_is_ignored():
    body = "```\n## stop-guard / macos-host\n```\n"
    assert plan(body, finding())["action"] == "append"


def test_secret_is_refused_without_echo():
    token = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    raw = refuse("", finding(claim=f"token {token}"), "unsafe_field")
    assert token not in raw


def test_field_injection_and_invalid_values_are_refused():
    refuse("", finding(claim="line\n## other / scope"), "unsafe_field")
    refuse("", finding(claim="bell\x07"), "unsafe_field")
    refuse("", finding(claim="code `x`"), "unsafe_field")
    refuse("", finding(date="2026-13-01"), "invalid_field")
    refuse("", finding(evidence="http://example.com/x"), "invalid_field")
    refuse("", finding(evidence="see the logs"), "invalid_field")
    refuse("", finding(evidence=f"{SHA}:../etc/passwd"), "invalid_field")
    refuse("", finding(topic="Stop Guard"), "invalid_field")
    refuse("", finding(status="maybe"), "invalid_field")
    refuse("", {**finding(), "extra": "x"}, "invalid_field")
    code, out, raw = run(None, finding())
    assert code == 2 and out["error"] == "invalid_input"


def test_stale_change_is_refused():
    body = apply("", plan("", finding()))
    refuse(body, finding(date="2026-11-01", claim="Older.", reason="r"), "stale_date")


STORED = (
    "Lead paragraph.\n\n"
    "## stop-guard / macos-host\n\n"
    "* Status: current\n\n"
    "* Date: 2026-12-01\n\n"
    "* Claim: Uses session\\_id key.\n\n"
    f"* Verified against: `{SHA}`\n\n"
    f"* Evidence: [{URL}]({URL})\n\n"
    "Tail paragraph after the entry.\n\n"
    "* user bullet kept\n"
)


def test_outline_stored_format_noop_and_patch():
    same = finding(claim="Uses session_id key.", evidence=URL)
    assert plan(STORED, same)["action"] == "noop"
    out = plan(STORED, {**same, "date": "2026-12-02", "claim": "Uses run key.", "reason": "Renamed."})
    assert out["findText"].startswith("## stop-guard / macos-host") and out["findText"].endswith(f"({URL})")
    new = apply(STORED, out)
    assert new.startswith("Lead paragraph.\n\n")
    assert new.endswith("\n\nTail paragraph after the entry.\n\n* user bullet kept\n")
    assert plan(new, {**same, "claim": "Uses run key."})["action"] == "noop"


def test_https_evidence_must_be_canonical():
    assert f"- Evidence: [{URL}]({URL})" in plan("", finding(evidence=URL))["text"]
    refuse("", finding(evidence=URL + "?token=x"), None)
    refuse("", finding(evidence="https://user:pw@example.com/x"), None)
    refuse("", finding(evidence="https://example.com/a(b)"), None)


def test_existing_entry_with_secret_is_refused_without_echo():
    token = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    body = STORED.replace("Uses session\\_id key.", f"Uses {token}.")
    raw = refuse(body, finding(claim="Other.", evidence=URL, reason="r"), "unsafe_entry")
    assert token not in raw


def test_nested_fence_hides_heading_and_unclosed_fence_fails_closed():
    nested = "````md\n```\n## stop-guard / macos-host\n```\n````\n"
    assert plan(nested, finding())["action"] == "append"
    refuse("```\n## stop-guard / macos-host\n", finding(), "unbalanced_fence")


def test_outline_autolink_evidence_is_recognised():
    # Outline saves a link whose text equals its URL as an autolink, so a re-read never sees [url](url).
    body = STORED.replace(f"[{URL}]({URL})", f"<{URL}>")
    same = finding(claim="Uses session_id key.", evidence=URL)
    assert plan(body, same)["action"] == "noop"
    out = plan(body, {**same, "date": "2026-12-02", "claim": "Uses run key.", "reason": "Renamed."})
    assert out["findText"].endswith(f"* Evidence: <{URL}>")
    assert f"`{URL}`" in out["text"]
    for bad in (f"<{URL}?page=2>", "<https://Example.com/x>", "<http://example.com/x>"):
        refuse(body.replace(f"<{URL}>", bad), same, "malformed_entry")
