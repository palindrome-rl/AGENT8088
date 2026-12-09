"""Only the files a request asks to create are required. Examples, usage lines, patterns, link targets and files
the user said to leave alone are not.

Each prompt below comes from a test run where the named file was demanded as "missing or empty". The model was then
told to create it: it wrote placeholder files into the user's folders, tried to write at the filesystem root, or
rewrote files the user had said to keep. Correct work ended NOT VERIFIED.
"""
import pytest

from agent8088 import completion as cc


@pytest.mark.parametrize("request_text,required,not_required", [
    # Usage lines: the arguments are sample inputs and outputs, not files to make.
    ("Write `jqlite.py` in this folder. `python jqlite.py '<filter>' file.json` reads the JSON file.",
     ["jqlite.py"], ["file.json"]),
    ("Write `runonce.sh`. Usage: `./runonce.sh NAME COMMAND [ARGS...]`, for example "
     "`./runonce.sh nightly-report /opt/report.sh --full \"Q3 sales\"`.",
     ["runonce.sh"], ["/opt/report.sh"]),
    ("`site/` is a saved catalog. Write `scrape.py`, run as `python scrape.py <start_url> <out.csv>`.",
     ["scrape.py"], ["out.csv"]),
    # A signature still names the program to write.
    ("Write `Clean-Old.ps1 -Path <folder> -Days <n>` that deletes old files.", ["Clean-Old.ps1"], []),
    # Stand-in parts: the real folder is not known, and the root is never meant.
    ("Write `clean.py`, run as `python clean.py contacts.csv <out_dir>`. Write `<out_dir>/clean.csv` with the header.",
     ["clean.py"], ["/clean.csv", "clean.csv"]),
    ("For each project folder in `projects/`, write `projects/<name>/summary.md`. Then write `projects/index.md`.",
     ["projects/index.md"], ["/summary.md"]),
    ("Write `backup.sh`. The archive is `DEST/<name>-YYYYMMDD-HHMMSS.tar.gz`.",
     ["backup.sh"], ["-YYYYMMDD-HHMMSS.tar.gz"]),
    ("Write `analyze.py` that writes the answers to `<out_dir>/answers.json`.\n\n`answers.json` has the totals.",
     ["analyze.py"], ["answers.json", "/answers.json"]),
    # Examples.
    ("Write `make_invoices.py` that writes one invoice per customer into `invoices/`, named like "
     "`invoices/INV-0001_acme-corp.txt`.", ["make_invoices.py"], ["invoices/INV-0001_acme-corp.txt"]),
    ("Write `csv2json.py`: it takes the path of a CSV file, like `C:\\Users\\me\\Desktop\\report.csv`, and writes the "
     "rows next to it (`report.json` for that example).", ["csv2json.py"], ["report.json"]),
    ("If the name is already taken, add ` (2)` before the extension (`x.tar.gz` becomes `x (2).tar.gz`). "
     "Write `Downloads/organize-log.txt` with one line per move.", ["Downloads/organize-log.txt"], ["x.tar.gz"]),
    # A quoted name with spaces is never split into a required tail.
    ("My `shots/` folder has screenshots named like `Screenshot 2026-03-04 at 9.30.00 PM.png`. Rename each one.",
     [], ["PM.png"]),
    # Link targets.
    ("Fix the links: markdown links `[text](path.md)` point to the renamed file.", [], ["path.md"]),
    # Files the user said to leave alone.
    ("Clean up `project/`. Files that only look similar, like `build.gradle`, `docs/build-guide.md`, `rebuild/` or "
     "`notes.log.md`, stay. Then write `project/cleanup-report.txt`.",
     ["project/cleanup-report.txt"], ["docs/build-guide.md", "notes.log.md"]),
    ("Don't touch `site/CHANGELOG.md` (it's history). Then write `site/brand-report.txt`.",
     ["site/brand-report.txt"], ["site/CHANGELOG.md"]),
])
def test_only_files_to_create_are_required(request_text, required, not_required):
    found = cc.named_output_paths(request_text)
    for path in required:
        assert path in found
    for path in not_required:
        assert path not in found


@pytest.mark.parametrize("request_text,required", [
    ("Write the summary to report.md", ["report.md"]),
    ("Create `out/report.json` from data.csv", ["out/report.json"]),
    ("Write `todo.py` and save the results as results.csv", ["todo.py", "results.csv"]),
    ("Write `clean.py` so that files over 1 GB are skipped.", ["clean.py"]),
    ("Build `index.html`, `style.css` and `app.js`.", ["index.html", "style.css", "app.js"]),
    ("Write `README.md` for the project.", ["README.md"]),
])
def test_files_the_request_asks_for_are_still_required(request_text, required):
    found = cc.named_output_paths(request_text)
    for path in required:
        assert path in found


@pytest.mark.parametrize("request_text,not_required", [
    ("Write `backup.sh`, run as `./backup.sh SRC DEST [KEEP]`, that backs up SRC into DEST.", ["SRC", "DEST"]),
    ("Write a `.bat` file to run, like `run.bat`, from this folder.", ["like"]),
    ("Clean up `project/`. Folders that only look similar, like `rebuild/`, stay.", ["rebuild"]),
])
def test_folders_that_are_examples_or_stand_ins_are_not_required(request_text, not_required):
    found = cc.named_output_dirs(request_text)
    for path in not_required:
        assert path not in found


def test_a_named_output_folder_is_still_required():
    assert "invoices" in cc.named_output_dirs("Write one invoice per customer into `invoices/`.")


def test_a_pattern_path_is_never_reported_missing_at_the_root(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "orders.json").write_text("[]", encoding="utf-8")
    missing = cc.missing_outputs("Write `sync.py`, then write `<out>/orders.json`.", "",
                                 [str(tmp_path / "sync.py")], [tmp_path])
    assert not any(m.startswith("/") for m in missing)
