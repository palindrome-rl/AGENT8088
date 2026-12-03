"""Failures a command reports as success get one line, so the model sees them.

curl exits 0 for a 404 page, and `python report.py > out.csv` exits 0 when nothing was printed. A model acts on an
error it is shown and walks past a plausible result that is wrong, so the harness names these from facts it can
read: the command line, its output, and the size of the file the redirect wrote.
"""
import os
import time

import pytest

from agent8088 import quiet_failures as Q
from agent8088 import write_checks as W

PY_404 = ("<!DOCTYPE HTML>\n<html lang=\"en\">\n<head>\n<title>Error response</title>\n</head>\n<body>\n"
          "<h1>Error response</h1>\n<p>Error code: 404</p>\n<p>Message: File not found.</p>\n</body>\n</html>")


# ---------------------------------------------------------------- HTTP error pages

@pytest.mark.parametrize("command,output,expected", [
    ("curl http://localhost:8000/game.js", PY_404, "404 File not found"),
    ("curl -s http://127.0.0.1:3000/api/items", "<pre>Cannot GET /api/items</pre>", "404 Not Found"),
    ("curl -i http://localhost:5000/x", "HTTP/1.1 500 INTERNAL SERVER ERROR\nContent-Type: text/html\n\noops",
     "500 INTERNAL SERVER ERROR"),
    ("curl http://localhost:5000/missing", "<!doctype html>\n<title>404 Not Found</title>\n<h1>Not Found</h1>",
     "404 Not Found"),
    ("curl localhost:8000/items/9", '{"detail":"Not Found"}', "404 Not Found"),
    ("Invoke-WebRequest http://localhost:8080/ -UseBasicParsing", "<html><head><title>403 Forbidden</title>",
     "403 Forbidden"),
    ("wget -qO- http://0.0.0.0:9000/", "<h1>502 Bad Gateway</h1>", "502 Bad Gateway"),
    ("curl -s http://127.0.0.1:{port}/health", "<pre>Cannot GET /health</pre>", "404 Not Found"),
])
def test_local_error_pages_are_named(command, output, expected):
    assert Q.http_error_page(command, output) == expected


def test_the_last_status_line_counts_after_redirects():
    output = "HTTP/1.1 301 Moved Permanently\nLocation: /x/\n\nHTTP/1.1 404 Not Found\n\nnope"
    assert Q.http_error_page("curl -iL http://localhost:8000/x", output) == "404 Not Found"
    output = "HTTP/1.1 404 Not Found\n\nHTTP/1.1 200 OK\n\nfine"
    assert Q.http_error_page("curl -iL http://localhost:8000/x", output) == ""


@pytest.mark.parametrize("command,output", [
    ("curl http://localhost:8000/", "<html><title>Tile game</title><h1>Tiles</h1></html>"),     # a working page
    ("curl https://example.com/missing", "<title>404 Not Found</title>"),                       # not local
    ("curl -f http://localhost:8000/x", PY_404 + "\nCommand exited with status 22."),           # already failed
    ("python check.py http://localhost:8000", "<title>404 Not Found</title>"),                  # not a request tool
    ("cat page.html", "<title>404 Not Found</title>"),                                           # a file, not a request
    ("curl -i http://localhost:8000/", "HTTP/1.0 200 OK\nServer: SimpleHTTP\n\n<p>Error code: 404</p>"),
])
def test_no_note_without_a_local_error_answer(command, output):
    assert Q.http_error_page(command, output) == ""


def test_the_note_says_how_to_make_it_fail():
    note = Q.http_error_note("404 Not Found")
    assert note.startswith("\n[note: the server answered 404 Not Found")
    assert "curl -f" in note


# ---------------------------------------------------------------- empty redirect targets

@pytest.mark.parametrize("command,expected", [
    ("python report.py > out.csv", ["out.csv"]),
    ("python report.py 1> out.csv", ["out.csv"]),
    ("python a.py > a.txt && python b.py > \"b c.txt\"", ["a.txt", "b c.txt"]),
    ("python report.py > out.csv 2> err.log", ["out.csv"]),
    ("python report.py >> log.txt", []),                 # an append keeps what was there
    ("python report.py 2> err.log", []),                 # only errors went there
    ("python report.py &> all.log", []),
    ("python report.py > /dev/null", []),
    ("python report.py > $OUT", []),
    ("> empty.txt", []),                                  # meant to make an empty file
    (": > empty.txt", []),
    ("cd sub && python report.py > out.csv", []),         # after a cd the path is ambiguous
    ("node -e \"[1].map(x => x * 2)\"", []),
    ("python report.py | sort > sorted.txt", ["sorted.txt"]),
])
def test_redirect_targets(command, expected):
    assert Q.redirect_targets(command) == expected


def test_an_empty_file_this_command_wrote_is_named(tmp_path):
    started = time.time() - 1
    (tmp_path / "out.csv").write_text("")
    assert Q.empty_outputs("python report.py > out.csv", "", [tmp_path], started) == ["out.csv"]


def test_a_file_with_content_is_fine(tmp_path):
    started = time.time() - 1
    (tmp_path / "out.csv").write_text("a,b\n1,2\n")
    assert Q.empty_outputs("python report.py > out.csv", "", [tmp_path], started) == []


def test_an_old_empty_file_is_not_this_commands(tmp_path):
    path = tmp_path / "out.csv"
    path.write_text("")
    old = time.time() - 3_600
    os.utime(path, (old, old))
    assert Q.empty_outputs("python report.py > out.csv", "", [tmp_path], time.time() - 1) == []


def test_a_failed_or_timed_out_command_gets_no_empty_note(tmp_path):
    started = time.time() - 1
    (tmp_path / "out.csv").write_text("")
    command = "python report.py > out.csv"
    assert Q.empty_outputs(command, "Traceback ...\nCommand exited with status 1.", [tmp_path], started) == []
    assert Q.empty_outputs(command, "Command timed out after 60s.", [tmp_path], started) == []


def test_the_first_folder_holding_the_file_decides(tmp_path):
    started = time.time() - 1
    first, second = tmp_path / "cwd", tmp_path / "artifacts"
    first.mkdir()
    second.mkdir()
    (first / "out.csv").write_text("rows\n")
    (second / "out.csv").write_text("")
    assert Q.empty_outputs("python r.py > out.csv", "", [first, second], started) == []


def test_the_empty_note_names_the_files():
    assert "out.csv is empty" in Q.empty_output_note(["out.csv"])
    assert "a.txt, b.txt are empty" in Q.empty_output_note(["a.txt", "b.txt"])


# ---------------------------------------------------------------- through run_tool

@pytest.fixture
def quiet(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "_turn_blocker_counts", {})
    monkeypatch.setattr(engine, "_choose_shell_cwd", lambda: tmp_path)
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", tmp_path / "artifacts")
    return engine


def test_run_tool_adds_the_error_page_note(quiet, monkeypatch):
    monkeypatch.setattr(quiet, "_run_tool", lambda *a, **k: PY_404)
    result = quiet.run_tool("execute_shell", {"command": "curl http://localhost:8000/game.js"})
    assert result.startswith(PY_404)
    assert "the server answered 404 File not found" in result


def test_run_with_service_checks_its_check_command(quiet, monkeypatch):
    monkeypatch.setattr(quiet, "_run_tool", lambda *a, **k: "<pre>Cannot GET /api</pre>")
    result = quiet.run_tool("run_with_service", {"service": "node server.js {port}",
                                                 "check": "curl -s http://127.0.0.1:{port}/api"})
    assert "the server answered 404 Not Found" in result


def test_run_tool_adds_the_empty_output_note(quiet, monkeypatch, tmp_path):
    def run(*_args, **_kwargs):
        (tmp_path / "totals.csv").write_text("")
        return ""
    monkeypatch.setattr(quiet, "_run_tool", run)
    result = quiet.run_tool("execute_shell", {"command": "python totals.py > totals.csv"})
    assert "totals.csv is empty" in result


def test_a_normal_command_gets_no_note(quiet, monkeypatch):
    monkeypatch.setattr(quiet, "_run_tool", lambda *a, **k: "3 files written")
    assert quiet.run_tool("execute_shell", {"command": "python build.py"}) == "3 files written"


def test_a_broken_check_never_breaks_the_result(quiet, monkeypatch):
    monkeypatch.setattr(quiet, "_run_tool", lambda *a, **k: "ok")
    monkeypatch.setattr(quiet.quiet_failures, "http_error_page", lambda *a: 1 / 0)
    assert quiet.run_tool("execute_shell", {"command": "curl http://localhost:1/"}) == "ok"


def test_file_reading_tools_get_no_note(quiet, monkeypatch):
    monkeypatch.setattr(quiet, "_run_tool", lambda *a, **k: PY_404)
    assert quiet.run_tool("read_text", {"path": "page.html"}) == PY_404


# ---------------------------------------------------------------- empty files written by write_file

@pytest.mark.parametrize("name", ["app.py", "data.json", "game.js", "index.html", "totals.csv", "rows.tsv"])
def test_an_empty_written_file_is_named(tmp_path, name):
    path = tmp_path / name
    path.write_text("  \n")
    assert W.check_file(path, node=None) == "the file is empty"


def test_an_empty_package_marker_is_normal(tmp_path):
    path = tmp_path / "__init__.py"
    path.write_text("")
    assert W.check_file(path, node=None) == ""


def test_a_csv_with_rows_is_not_parsed(tmp_path):
    path = tmp_path / "totals.csv"
    path.write_text("month,total\n2026-01,12.50\n")
    assert W.check_file(path, node=None) == ""


def test_other_kinds_are_still_not_checked(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("")
    assert W.check_file(path, node=None) == ""
