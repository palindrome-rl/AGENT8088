"""When the last reply answers a completion check only, the answer still leads with the summary of the work.

Seen in test runs: the model summarised what it built and tested, a check asked about one thing (a missing file, a
secrets-scan hit, a part of the request), and its last reply answered only that. The user never saw what was done.
"""
from agent8088.trajectory import TrajectoryState
from tests.test_completion_pipeline import (  # noqa: F401
    Script,
    _call,
    eng,
    failing_then_ok,
    run,
)

SUMMARY = ("Built the parser in csvq.py and tested it: quoted fields, embedded commas, the header row and empty "
           "lines all pass in tests/test_csvq.py (14 passed). Usage is in README.md.")


def _state():
    return TrajectoryState({}, goal="build csvq")


def test_a_short_follow_up_reply_brings_back_the_summary():
    state = _state()
    state.hold_reply(SUMMARY)
    state.hold_reply("The file is there: ls shows 78 bytes.")
    assert state.earlier_summary("The file is there: ls shows 78 bytes.") == SUMMARY


def test_a_final_reply_that_repeats_the_summary_gets_nothing_added():
    state = _state()
    state.hold_reply(SUMMARY)
    final = SUMMARY + " I also checked the file is there."
    state.hold_reply(final)
    assert state.earlier_summary(final) == ""


def test_a_single_reply_gets_nothing_added():
    state = _state()
    state.hold_reply(SUMMARY)
    assert state.earlier_summary(SUMMARY) == ""


def test_a_summary_written_before_more_changes_says_so():
    state = _state()
    state.hold_reply(SUMMARY)
    state.data["mutation_count"] = state.mutation_count() + 1
    state.hold_reply("Shortened the hashes in REGRESSION.md.")
    kept = state.earlier_summary("Shortened the hashes in REGRESSION.md.")
    assert kept.startswith(SUMMARY)
    assert "Files changed after this summary" in kept


def test_dropping_the_held_reply_forgets_the_summary():
    state = _state()
    state.hold_reply(SUMMARY)
    state.drop_held_reply()
    state.hold_reply("Short reply.")
    assert state.earlier_summary("Short reply.") == ""


def test_the_answer_leads_with_the_summary_after_a_parts_check(eng, monkeypatch):
    first = ("Sales figures summary: revenue grew 12 percent year on year, led by the northern region, while "
             "returns fell to 3 percent and the average order value rose to 41 dollars.")
    script = Script(eng, monkeypatch, [first, "The three biggest risks are churn, pricing and supply."])
    answer = run(eng, "Please:\n1. summarize the sales figures\n2. list the three biggest risks", script)
    assert script.nudges("not been addressed")
    assert answer.startswith(first)
    assert "After the final checks: The three biggest risks are churn, pricing and supply." in answer


def test_the_setting_turns_it_off(eng, monkeypatch):
    monkeypatch.setattr(eng, "KEEP_EARLIER_SUMMARY", False)
    first = ("Sales figures summary: revenue grew 12 percent year on year, led by the northern region, while "
             "returns fell to 3 percent and the average order value rose to 41 dollars.")
    script = Script(eng, monkeypatch, [first, "The three biggest risks are churn, pricing and supply."])
    answer = run(eng, "Please:\n1. summarize the sales figures\n2. list the three biggest risks", script)
    assert answer.startswith("The three biggest risks")


def test_the_verdict_reads_the_last_reply_not_the_summary(eng, monkeypatch):
    # The summary admitted a gap that the follow-up settled; the headline must not come from the older words.
    first = ("Sales figures summary: revenue grew 12 percent year on year. I could not list the risks yet because "
             "the risk register was not opened, but every other figure was checked against the source sheet.")
    script = Script(eng, monkeypatch, [first, "The three biggest risks are churn, pricing and supply."])
    answer = run(eng, "Please:\n1. summarize the sales figures\n2. list the three biggest risks", script)
    assert not answer.startswith("NOT VERIFIED")


def test_a_reply_a_check_rejected_is_not_kept():
    from agent8088.trajectory import TrajectoryState
    state = TrajectoryState({}, goal="g", message_count=1)
    wrong = "I have prepared everything for you. Please install Node yourself and run npm start to see the app."
    state.hold_reply(wrong)
    state.reject_summary(wrong)
    state.hold_reply("Done: started it.")
    assert state.earlier_summary("Done: started it.") == ""
