"""A file grep that counts zero matches is not a failed check.

A `grep -c` that reads a file and counts no lines exits 1 by design. Inside an `&&` chain that exit ends the
chain, and the run was recorded as a failed check that no later clean rerun settled, so a passing build ended
"not verified".
"""

from agent8088.trajectory import TrajectoryState


def _ran(state, command, result, verdict="failed"):
    op = {"tool": "execute_shell", "status": "running"}
    state.after_tool(op, result, failed=False, blocked=False, mutated=False, verdict=verdict, command=command)


_BUILT = "dist/app.js  14.4kb\n=== BUILD OK ===\n6 orders\n=== RUN OK ===\n--- self-contained check ---\n"


def test_a_file_grep_counting_zero_matches_does_not_fail_the_chain_in_front_of_it():
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "rm -rf dist && npm run build && node dist/app.js && grep -c 'from \"dayjs\"' dist/app.js "
                "&& ls -la dist/", _BUILT + "0\nCommand exited with status 1.")
    assert not state.check_failing()


def test_grep_count_spelled_with_long_or_combined_flags_is_the_same():
    for grep in ("grep --count dayjs dist/app.js", "grep -ci dayjs dist/app.js", "grep -E -c 'a|b' dist/app.js"):
        state = TrajectoryState({}, goal="g", message_count=1)
        _ran(state, f"npm run build && {grep}", _BUILT + "0\nCommand exited with status 1.")
        assert not state.check_failing(), grep


def test_a_count_of_a_piped_check_still_fails():
    # `npm test | grep -c passing` printing 0 can mean the tests never passed: the count is of the check itself.
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "npm test | grep -c passing", "0\nCommand exited with status 1.")
    assert state.check_failing()


def test_a_chain_that_stops_after_a_nonzero_count_still_fails():
    # The count matched, so grep exited 0; something after it failed.
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "npm run build && grep -c dayjs dist/app.js && node dist/app.js",
         _BUILT + "3\nCommand exited with status 1.")
    assert state.check_failing()


def test_a_check_that_fails_before_the_count_still_fails():
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "npm run build && grep -c dayjs dist/app.js",
         "Error: Build failed with 1 error\n0\nCommand exited with status 1.")
    assert state.check_failing()


def test_another_exit_status_is_still_a_failure():
    # grep exits 2 on a real error (a missing file); only 1 means "no lines matched".
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "npm run build && grep -c dayjs dist/app.js", _BUILT + "0\nCommand exited with status 2.")
    assert state.check_failing()


def test_a_chain_joined_with_semicolons_is_not_read():
    # With `;` the exit status is the last step's, so the zero count is not what stopped the command.
    state = TrajectoryState({}, goal="g", message_count=1)
    _ran(state, "npm test; grep -c dayjs dist/app.js", "1 failing\n0\nCommand exited with status 1.")
    assert state.check_failing()
