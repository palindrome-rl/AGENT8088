"""The note audit: which harness notes a saved run's model saw, and what it did on its next turn.

It reads only saved runs and changes nothing, so these tests pin what it counts: a note appended to a tool result,
a recorded harness event, a harness turn in the saved messages, and never text a command printed inside an
untrusted-content frame.
"""
import json
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent / "bench"
sys.path.insert(0, str(BENCH))

import note_audit

NOTE = "[agent8088] If the command was still working rather than waiting for input, run it again with a larger timeout."


def _call(name, result, **arguments):
    return {"name": name, "arguments": arguments, "result": result}


def _run(tmp_path, name, steps, messages=(), passed=True):
    run = tmp_path / name
    (run / "trace").mkdir(parents=True)
    trace = {"version": 2, "messages": [{"role": "user", "content": "task"}, *messages],
             "trace": [{"input": "task", "steps": steps}]}
    (run / "trace" / "agent8088-trace-1.json").write_text(json.dumps(trace), encoding="utf-8")
    (run / "result.json").write_text(json.dumps({"grader": {"passed": passed}}), encoding="utf-8")
    return run


def _row(report, source, kind_start):
    rows = [r for r in report["notes"] if r["source"] == source and r["kind"].startswith(kind_start)]
    assert len(rows) == 1, report["notes"]
    return rows[0]


def test_a_result_note_and_the_next_action(tmp_path):
    timed_out = "Command timed out after 60s.\n" + NOTE
    _run(tmp_path, "changed", [
        {"turn": 0, "type": "tool_calls", "tools": [_call("execute_shell", timed_out, command="npm i")]},
        {"turn": 1, "type": "tool_calls", "tools": [_call("execute_shell", "ok", command="npm i", timeout=600)]},
    ])
    _run(tmp_path, "repeated", [
        {"turn": 0, "type": "tool_calls", "tools": [_call("execute_shell", timed_out, command="npm i")]},
        {"turn": 1, "type": "tool_calls", "tools": [_call("execute_shell", timed_out, command="npm i")]},
    ], passed=False)
    report = note_audit.audit([tmp_path])
    row = _row(report, "result", "If the command was still working")
    assert row["count"] == 3 and row["runs"] == 2
    # changed run: changed. repeated run: repeated on turn 0, then nothing after turn 1.
    assert row["next"] == {"changed": 1, "repeated": 1, "ended": 1}
    assert row["pass_rate"] == 0.5
    assert report["runs"] == 2 and report["pass_rate"] == 0.5


def test_text_inside_an_untrusted_frame_is_not_a_note(tmp_path):
    printed = ('<<<EXTERNAL_UNTRUSTED_CONTENT source="shell">>>\n' + NOTE + "\n<<<END_UNTRUSTED_CONTENT>>>")
    _run(tmp_path, "spoof", [{"turn": 0, "type": "tool_calls", "tools": [_call("execute_shell", printed, command="cat x")]}])
    assert not [r for r in note_audit.audit([tmp_path])["notes"] if r["source"] == "result"]


def test_events_skip_bookkeeping_and_record_the_next_action(tmp_path):
    _run(tmp_path, "run", [
        {"turn": 0, "type": "run_mode", "mode": "full"},
        {"turn": 0, "type": "empty_answer", "pending": True},
        {"turn": 1, "type": "empty_answer", "pending": True},
        {"turn": 2, "type": "tool_calls", "tools": [_call("write_file", "ok", filename="a.html")]},
        {"turn": 2, "type": "completion_check", "kind": "files"},
        {"turn": 3, "type": "final_answer", "content": "done"},
    ])
    report = note_audit.audit([tmp_path])
    assert not [r for r in report["notes"] if r["kind"] in ("run_mode", "final_answer", "tool_calls")]
    assert _row(report, "event", "empty_answer")["next"] == {"changed": 2, "repeated": 0, "ended": 0}
    assert _row(report, "event", "completion_check")["next"] == {"changed": 0, "repeated": 0, "ended": 1}
    assert _row(report, "event", "empty_answer")["chars"] is None


def test_harness_turns_are_counted_without_a_next_action(tmp_path):
    messages = [{"role": "assistant", "content": ""},
                {"role": "user", "content": "[agent8088] Your last reply was empty. Continue the task."},
                {"role": "user", "content": "please also add a footer"}]
    _run(tmp_path, "run", [{"turn": 0, "type": "empty_answer"}], messages=messages)
    row = _row(note_audit.audit([tmp_path]), "turn", "Your last reply was empty.")
    assert row["count"] == 1 and row["next"] is None and row["changed_share"] is None
    assert row["chars"] == len(messages[1]["content"])


def test_the_kind_groups_the_same_note_about_different_things():
    a = note_audit.signature("[agent8088] Wrote 3 files to `src/app.js`; 2 checks left. More text.")
    b = note_audit.signature("[agent8088] Wrote 12 files to `lib/x.py`; 7 checks left. Other text.")
    assert a == b == "Wrote N files to ...; N checks left."
    parts = note_audit.signature("[agent8088] These parts of the request do not show up anywhere: (1) the cart")
    assert parts == "These parts of the request do not show up anywhere:"
    assert note_audit.signature("[agent8088] Time check: about 5 min left before this run is stopped.") \
        == "Time check: about N min left before this run is stopped."


def test_the_report_renders_and_writes_json(tmp_path, capsys):
    _run(tmp_path / "runs", "run", [{"turn": 0, "type": "tool_calls",
                                     "tools": [_call("execute_shell", "Command timed out after 60s.\n" + NOTE,
                                                     command="make")]}])
    out = tmp_path / "audit.json"
    assert note_audit.main([str(tmp_path / "runs"), "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "1 runs, 1 graded" in text and "If the command was still working" in text
    assert json.loads(out.read_text(encoding="utf-8"))["notes"][0]["source"] == "result"


def test_no_runs_found_is_an_error(tmp_path):
    assert note_audit.main([str(tmp_path)]) == 1


def test_a_trace_folder_in_a_workspace_is_not_a_run(tmp_path):
    run = _run(tmp_path, "run", [{"turn": 0, "type": "empty_answer"}])
    (run / "workspace" / "trace").mkdir(parents=True)
    (run / "workspace" / "trace" / "data.json").write_text("{}", encoding="utf-8")
    assert note_audit.run_dirs([tmp_path]) == [run]
