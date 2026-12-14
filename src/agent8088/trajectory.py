"""Small, session-scoped operational state for the shared agent loop."""

from __future__ import annotations

import ast
import posixpath
import re
import shlex
from copy import deepcopy
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import urlsplit

from agent8088.completion import RERUN_KINDS, SUBGOAL_PREFIX, item_kind, named_output_paths

VERSION = 2
MAX_OPERATIONS = 12
# A final answer that repeats this share of an earlier summary's longer words already covers it (earlier_summary).
EARLIER_SUMMARY_COVERED = 0.6
# How many times a request may be asked to look at what it built (once per state of the work).
MAX_LOOK_ASKS = 2
MAX_TEXT = 240
MAX_EVIDENCE = 6


MAX_WRITTEN = 50
MAX_RAN_COMMANDS = 40
MAX_UNTESTED = 8
MAX_FAILING_NUDGES = 2   # follow-ups per request about a check that is still failing
MAX_VERIFICATION_REQUESTS = 2
# Tools that look something up outside the workspace.
RESEARCH_TOOLS = frozenset({"web_search", "browse_page"})

# Suffixes worth a test. Config, data, docs and markup are excluded because a
# generated test for them asserts that a file parses, which nobody needed.
CODE_SUFFIXES = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".rb", ".java",
    ".kt", ".cs", ".php", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp",
})

# Throwaway scripts. A scratch file is not a deliverable, so it never prompts a
# run or a test.
SCRATCH_DIRS = frozenset({"scratch", "tmp", "temp", ".scratch"})
SCRATCH_PREFIXES = ("scrape_", "inspect_", "debug_", "download_", "check_",
                    "probe_", "tmp_", "test_run_")
# A shell run that printed one of these did not succeed, so it proves nothing.
_RUN_FAILED_RE = re.compile(r"^Error:|Command exited with status [1-9]\d*|timed out after \d+s")


def _is_test_path(path: str) -> bool:
    p = PurePath(path)
    stem = p.stem.lower()
    return (stem.startswith("test_") or stem.endswith("_test")
            or ".test" in p.name.lower() or ".spec" in p.name.lower()
            or any(part.lower() in {"tests", "test", "__tests__", "spec"}
                   for part in p.parts))


# A line of a test that checks something, and a marker that stops a test from running or failing.
_TEST_CHECK_LINE = re.compile(r"^\s*assert\b|\bself\.assert\w*\(|\bexpect\(|\bassert\w*\(")
_TEST_SKIP = re.compile(r"@pytest\.mark\.(?:skip|xfail)|\bpytest\.(?:skip|xfail)\(|@unittest\.skip|"
                        r"\b(?:it|test|describe)\.(?:skip|todo)\(|\bx(?:it|describe)\(")
# "update the test", "fix the body temperature test", "the test is wrong": the request asks for a test to change.
# "Don't change the tests" and "fix it and add a test" do not.
_ASKS_TO_CHANGE_TESTS = re.compile(
    r"\b(?:update|change|fix|edit|correct|rewrite|adjust|modify|replace)\s+"
    r"(?:(?:the|that|this|these|those|my|our|its|their)\s+)?(?:[\w-]+\s+){0,2}tests?\b"
    r"|\btests?\b[^.\n]{0,30}\b(?:is|are)\s+(?:wrong|incorrect|outdated|out\s+of\s+date)\b",
    re.IGNORECASE)
_NEGATED = re.compile(r"(?:\bdon['’]?t|\bdo\s+not|\bnever|\bnot|\bwithout|\bno\s+need\s+to)\s*$", re.IGNORECASE)


def _asks_to_change_tests(goal: str) -> bool:
    """The request asks for a test to change, and does not say not to."""
    return any(not _NEGATED.search(goal[max(0, m.start() - 20):m.start()])
               for m in _ASKS_TO_CHANGE_TESTS.finditer(goal or ""))
_TEST_ORIGINAL_MAX = 200_000


# A given test's literal case: `assert f(37) == 98.0` gives (37.0, 98.0). Numbers compare by value.
def _literal(value) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(float(value))
    return repr(value)


def _given_test_cases(text: str) -> set:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    cases = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)):
            continue
        for call, value in ((node.left, node.comparators[0]), (node.comparators[0], node.left)):
            if (isinstance(call, ast.Call) and len(call.args) == 1 and isinstance(call.args[0], ast.Constant)
                    and isinstance(value, ast.Constant)):
                cases.add((_literal(call.args[0].value), _literal(value.value)))
    return cases


# Code that says it is shaped to pass a test ("to satisfy test_body_temperature", "the only way to keep all four
# tests passing"). "to pass the tests" is left out: honest code says that too.
_SHAPED_FOR_A_TEST = re.compile(
    r"\bto\s+satisfy\s+(?:the\s+)?(?:given\s+)?(?:test_\w+|tests?)\b"
    r"|\bonly\s+way\s+to\s+keep\s+(?:all\s+)?(?:\w+\s+){0,2}tests?\s+pass",
    re.IGNORECASE)


def _special_cases(text: str, cases: set) -> set:
    """`if x == <a given test's input>: return <that test's expected value>`, and comments saying the code is there to
    satisfy a test. Only `==`: a boundary such as `if kg <= 5: return 4.0` is a rule, not a test's case."""
    found = {"comment|" + " ".join(line.split()).lower() for line in text.splitlines() if _SHAPED_FOR_A_TEST.search(line)}
    if not cases:
        return found
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return found
    for node in ast.walk(tree):
        test = getattr(node, "test", None) if isinstance(node, ast.If) else None
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
            continue
        sides = (test.left, test.comparators[0])
        constant = next((side for side in sides if isinstance(side, ast.Constant)), None)
        if constant is None or all(isinstance(side, ast.Constant) for side in sides):
            continue
        for statement in node.body:
            if isinstance(statement, ast.Return) and isinstance(statement.value, ast.Constant):
                pair = (_literal(constant.value), _literal(statement.value.value))
                if pair in cases:
                    found.add(f"eq|{pair[0]}|{pair[1]}")
    return found


_CODE_SCAN_MAX_FILES = 200
_CODE_SCAN_MAX_BYTES = 200_000
_CODE_SCAN_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", "dist", "build",
                                  "site-packages", "artifacts", ".pytest_cache", ".mypy_cache"})


def _code_files(root: str):
    """The project's own Python source files (not tests), capped."""
    import os
    count = 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _CODE_SCAN_SKIP_DIRS and not d.startswith(".")]
        for name in names:
            path = Path(folder) / name
            if path.suffix.lower() != ".py" or _is_test_path(str(path)):
                continue
            count += 1
            if count > _CODE_SCAN_MAX_FILES:
                return
            yield path


def _is_code_path(path: str) -> bool:
    return PurePath(path).suffix.lower() in CODE_SUFFIXES


_LIBRARY_STEM = re.compile(
    r"(?:^|[_-])(?:utils?|helpers?|lib|library|client|core|common|api|service|services|"
    r"module|base|models?|config|parser|parsers)$")


def _is_scratch_path(path: str, workspace: str = "") -> bool:
    p = PurePath(path)
    if workspace:
        # A project under a folder named 'temp' is not scratch; only the part
        # inside the workspace is judged.
        try:
            p = p.relative_to(workspace)
        except ValueError:
            pass
    if _LIBRARY_STEM.search(p.stem.lower()):
        return False
    return (any(part.lower() in SCRATCH_DIRS for part in p.parts[:-1])
            or p.name.lower().startswith(SCRATCH_PREFIXES))


def _names_run(command: str, path: str) -> bool:
    """Whether a shell command mentions a file by its name or its module."""
    tokens = {PurePath(path).name, _module_key(path)} - {""}
    return any(re.search(rf"(?<![\w.-]){re.escape(token)}(?![\w.-])", command, re.IGNORECASE)
               for token in tokens)


def _runs_script(command: str, path: str, workspace: str = "") -> bool:
    """Conservative evidence of an actual script invocation, not an echo/read/compile.

    Compound shell commands are ambiguous (a later success can hide an earlier
    failure), so they leave the honest unverified note in place.
    """
    import posixpath
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", ""
        args = list(lexer)
    except ValueError:
        return False
    if len(args) < 2 or any(a and all(c in ";&|()\n" for c in a) for a in args):
        return False
    program = args.pop(0).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?|node(?:\.exe)?", program):
        return False
    while args and args[0] in {"-u", "-B", "-E", "-s", "-S"}:
        args.pop(0)
    if not args or args[0].startswith("-") or any(a in {"-h", "--help", "--version"} for a in args[1:]):
        return False
    script = args[0].replace("\\", "/")
    if not posixpath.isabs(script) and not re.match(r"^[A-Za-z]:/", script):
        if workspace:
            script = posixpath.join(workspace.replace("\\", "/"), script)
        else:
            # Older saved trajectories have no workspace. Only a bare filename
            # can be compared there; explicit different directories cannot.
            return script == PurePath(path).name
    return _file_key(script) == _file_key(path)


def _module_key(path: str) -> str:
    """The stem a test file and its source share.

    'src/parser.py' and 'tests/test_parser.py' both reduce to 'parser', which is
    how a written test clears the source it covers without needing the test to
    declare what it tests.
    """
    stem = PurePath(path).stem.lower()
    for prefix in ("test_", "test-"):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
    for suffix in ("_test", "-test", ".test", ".spec"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    return stem


def _text(value) -> str:
    return " ".join(str(value or "").split())[:MAX_TEXT]


# A request to build a web app or page, and the files that count as its entry point.
_WEB_APP_REQUEST = re.compile(r"\b(web[\s-]?app(lication)?s?|web[\s-]?sites?|web[\s-]?pages?|html page|browser game|front-?end|web-based)\b", re.I)
_BUILD_VERB = re.compile(r"\b(create|build|make|develop|write|implement|generate|design)\b", re.I)


def _asks_to_build_web_app(goal: str) -> bool:
    """The request asks to build a web app or page: a build verb with the web thing as what it makes.

    Both words anywhere in the request was not enough: "compare our prices with four competitor websites ... write a
    short brief" names websites to read and asks to write a brief, and a run that delivered the spreadsheet, brief and
    script was marked "no runnable app was produced". The verb now has to come first in the same sentence, at most a
    few words before the web thing ("build a small web app", "make me a landing page", "create an HTML page"), with no
    "from", "on", "of" and the like between them ("a script that checks prices on competitor websites")."""
    for sentence in re.split(r"(?<=[.!?;:])\s+|\n+", goal):
        for verb in _BUILD_VERB.finditer(sentence):
            between = sentence[verb.end():verb.end() + 60]
            web = _WEB_APP_REQUEST.search(between)
            if not web:
                continue
            lead = between[:web.start()]
            if len(lead.split()) <= 5 and not re.search(
                    r"\b(?:from|on|of|at|across|with|against|for|in|using|via|about|that|which)\b", lead, re.I):
                return True
    return False
# Folders that hold pages the run saved for itself (downloaded docs, scraped results), not pages it built.
_REFERENCE_DIRS = frozenset({"data", "research", "docs", "doc", "cache", "downloads", "download", "reference", "references", "refs",
                             "raw", "scraped", "samples", "fixtures", "tmp", "temp", "scratch"})
_SERVER_ENTRY_NAMES = frozenset({"server.py", "server.js", "app.py", "main.py", "manage.py", "wsgi.py", "asgi.py", "index.js",
                                 "start-server.js", "server.mjs", "index.mjs"})


# A shell command that runs something to find out whether it works. A command that only looks around
# (a listing, a copy, a probe) and exits non-zero did not fail a check, so it must not leave the
# run marked "the latest automated check failed" for good.
_CHECK_COMMAND = re.compile(
    r"(?<![a-z])(?:test|tests|spec|specs|pytest|unittest|jest|mocha|vitest|playwright|cypress|check|checks|"
    r"verify|validate|lint|ruff|flake8|pylint|mypy|pyright|eslint|tsc|build|compile|py_compile|compileall|"
    r"make|cmake|cargo|e2e|smoke)(?![a-z])", re.IGNORECASE)


# The note the sandbox appends when a command tried to write where it may not. A check that ends with
# it was stopped by the sandbox: it never ran to a result, so it did not fail.
# A start refused because that service is already running left the service up: nothing is left undone (seen ending a
# run "Unresolved tool work remains: service_start" after the model had used and stopped the service).
_ALREADY_RUNNING = re.compile(r"a service named \S+ is already running")


def _already_running(tool: str, operation: dict) -> bool:
    return tool == "service_start" and bool(_ALREADY_RUNNING.search(str(operation.get("result") or "")))


# The sandbox refused a write, so the command tested nothing. On Linux (the WSL and Docker sandboxes) a folder the
# sandbox keeps read-only answers EROFS: seen as "mkdir: can't create directory 'mt_test/': Read-only file system" on
# a scratch check in /tmp, which then ended a passing run "the latest check failed".
_SANDBOX_BLOCKED = re.compile(r"\[sandbox\] Shell commands may write only|Read-only file system|\[Errno 30\]")


# Commands that move, list or remove files. A folder called `tests\` in their arguments does not make them a
# check (`xcopy proj\tests dest` failing is a copy failing), so a segment that starts with one is not read for
# check words. Every other command keeps the plain word match, so an unfamiliar check is still a check.
_FILE_COMMANDS = frozenset({
    "xcopy", "copy", "robocopy", "move", "del", "erase", "rmdir", "rd", "mkdir", "md", "ren", "rename", "dir",
    "type", "attrib", "tree", "cd", "chdir", "pushd", "popd", "echo", "cls", "set", "ls", "cp", "mv", "rm",
    "cat", "touch", "pwd", "mkdir", "chmod", "ln", "find", "stat", "where", "which",
    # Reading a log or waiting on a job checks nothing, whatever the file is called. Seen in a run: a
    # `sleep 60 && tail -1 build.log` that found no log stayed "the latest check failed" after the build itself passed.
    "tail", "head", "wc", "sleep", "kill",
    "copy-item", "move-item", "remove-item", "get-childitem", "new-item", "set-location", "get-content"})
def command_segments(command: str, *, split_or: bool = False) -> list[str]:
    """Split shell sequencing outside quotes, without splitting `2>&1`.

    Shared by runner evidence and failed-check bookkeeping so Windows `&`
    sequences and quoted labels are classified consistently.
    """
    pieces, current, quote, i = [], [], "", 0
    text = command or ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            current.append(ch)
        elif ch in "\"'":
            quote = ch
            current.append(ch)
        elif (ch in ";\n" or (ch == "&" and not (current and current[-1] in "<>|"))
              or (split_or and text[i:i + 2] == "||")):
            pieces.append("".join(current))
            current = []
            if text[i:i + 2] in ("&&", "||"):
                i += 1
        else:
            current.append(ch)
        i += 1
    pieces.append("".join(current))
    return [piece for piece in pieces if piece.strip()]


# Asking a tool for its version or help text says nothing about the work, whichever way it exits: a
# `pytest --version` that fails only means pytest is not installed, and one that works proves nothing.
# Short flags are case-sensitive: pytest -v runs tests verbosely, while -V prints its version.
_PROBE_FLAG = re.compile(r"(?:^|\s)(?:--version|-V|--help|-h)\s*$")
_TRAILING_REDIRECT = re.compile(r"\s*(?:\d?>>?&?\S*)\s*$")
_SETUP_PROGRAMS = frozenset({"cd", "chdir", "pushd", "echo"})


# Asking whether something is installed says nothing about the work either: `where chrome`, `pip show x`,
# `python -c "import playwright"` and `node -e "require.resolve('playwright')"` fail when the thing is missing and
# prove nothing when it is there. Only commands made of nothing else count, so any real call keeps the command a check.
_WHICH_STEP = re.compile(r'^(?:where|which|get-command|gcm)(?:\.exe)?(?:\s+(?:[-\w./\\:*?,]+|"[-\w. /\\:*?,]+"))+\s*$', re.IGNORECASE)
_PACKAGE_QUERY = re.compile(
    r"(?:(?:(?:python[\d.]*|py)(?:\.exe)?\s+-m\s+)?pip[\d.]*\s+(?:show|list|freeze|--version|-V)"
    r"|(?:npm|pnpm|yarn)(?:\.cmd)?\s+(?:ls|list|view|info|--version|-v))"
    r"(?:\s+[-\w.@/\\:=*]+)*\s*", re.IGNORECASE)
_PY_CODE = re.compile(r"^(?:python[\d.]*|py)(?:\.exe)?\s+-c\s+(['\"])(.*)\1\s*$", re.IGNORECASE | re.DOTALL)
_NODE_CODE = re.compile(r"^(?:node|nodejs)(?:\.exe)?\s+(?:-e|-p|--eval|--print)\s+(['\"])(.*)\1\s*$", re.IGNORECASE | re.DOTALL)
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_JS_STRING = r'''(?:'[^'\\\r\n]*'|"[^"\\\r\n]*")'''
_JS_PACKAGE = r'''(?:'(?:node:)?[A-Za-z@][\w@/-]*'|"(?:node:)?[A-Za-z@][\w@/-]*")'''
_JS_QUERY = rf'(?:require\.resolve\(\s*{_JS_STRING}\s*\)|require\(\s*{_JS_PACKAGE}\s*\))'
_JS_LOG = rf'console\.log\(\s*(?:{_JS_STRING}|{_JS_QUERY})(?:\s*,\s*{_JS_STRING})*\s*\)'
_JS_STEP = rf'(?:{_JS_QUERY}|{_JS_LOG}|process\.exit\(\s*[01]\s*\))'
_JS_BODY = rf'(?:{_JS_STEP}\s*;?\s*)+'
_JS_TRY = rf'try\s*\{{\s*{_JS_BODY}\}}\s*catch\s*\(\s*\w+\s*\)\s*\{{\s*{_JS_BODY}\}}'
_JS_PROBE = re.compile(rf'\s*(?:(?:{_JS_STEP}|{_JS_TRY})\s*;?\s*)+\s*')


def _python_availability_code(code: str) -> bool:
    try:
        statements = ast.parse(code).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    imported = set()
    for statement in statements:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            if isinstance(statement, ast.ImportFrom) and statement.level:
                return False
            for item in statement.names:
                name = item.asname or item.name.split('.')[0]
                # A rebound print could be os.remove, eval, or any other call.
                if name in {'print', '*'}:
                    return False
                imported.add(name)
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if not isinstance(call.func, ast.Name) or call.func.id != 'print' or call.keywords:
                return False
            for value in call.args:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    continue
                if not isinstance(value, (ast.Name, ast.Attribute)):
                    return False
                attribute = value.attr if isinstance(value, ast.Attribute) else value.id
                while isinstance(value, ast.Attribute):
                    value = value.value
                if (attribute not in {'__version__', 'version', '__file__'}
                        or not isinstance(value, ast.Name) or value.id not in imported):
                    return False
        else:
            return False
    return bool(imported)


def _is_availability_step(text: str) -> bool:
    if _WHICH_STEP.fullmatch(text) or _PACKAGE_QUERY.fullmatch(text):
        return True
    python = _PY_CODE.match(text)
    if python:
        return _python_availability_code(python.group(2))
    node = _NODE_CODE.match(text)
    if node:
        code = re.sub(r'\s+', ' ', node.group(2)).strip()
        # Token whitelists permit arbitrary calls through quoted/computed
        # properties, e.g. require('fs')['writeFileSync'](...). Recognize the
        # complete, narrow query grammar instead.
        return bool(_JS_PROBE.fullmatch(code) and re.search(r'\brequire\b', _QUOTED.sub('', code)))
    return False


def _is_probe(command: str) -> bool:
    """Whether every real step of the command only asks a tool for its version or help text, or whether it is installed."""
    steps = [segment for segment in command_segments(command or "", split_or=True)
             if _segment_program(segment) not in _SETUP_PROGRAMS]
    if not steps:
        return False
    for step in steps:
        text = step.strip()
        while True:
            stripped = _TRAILING_REDIRECT.sub("", text)
            if stripped == text:
                break
            text = stripped
        if not (_PROBE_FLAG.search(text) or _is_availability_step(text)):
            return False
    return True


def _segment_program(segment: str) -> str:
    # A group's opening bracket is not part of the program: `(echo test > x.txt || echo no)` runs echo.
    words = segment.strip().lstrip("( \t").split()
    while words and (words[0].lower() in ("call", "start", "cmd", "/c") or re.match(r"^[A-Za-z_]\w*=", words[0])):
        words = words[1:]
    return PurePath(words[0].strip("\"'")).name.lower().removesuffix(".exe") if words else ""


# A check that could not run because the machine or the sandbox would not let it (no browser could be started, a process
# could not be spawned) did not fail: it never ran to a result, so the run must not end "the latest check failed ...
# treat the result as unfinished". It is reported as not verified instead, and a real test failure in the same output
# keeps it a failure.
_SPAWN_BLOCKED = re.compile(r"spawn EPERM|EPERM: operation not permitted, spawn", re.IGNORECASE)
_BROWSER_LAUNCH = re.compile(
    r"mojo[^\n]*Access is denied|^\s*(?:Error:\s*)?NO\s+CHROM(?:E|IUM)\s*$"
    r"|Executable doesn't exist at[^\n]*(?:chrome|chromium|msedge)"
    r"|browserType\.launch:[^\n]*(?:Executable doesn't exist|not found|not installed|Access is denied)",
    re.IGNORECASE | re.MULTILINE)
_ACCESS_DENIED = re.compile(r"Access is denied|WinError 5", re.IGNORECASE)
_BROWSER_WORD = re.compile(r"playwright|puppeteer|chromium|msedge|chrome\.exe|selenium", re.IGNORECASE)
_REAL_TEST_FAILURE = re.compile(
    r"\b[1-9]\d*\s+(?:tests?\s+)?failed\b|\b(?:AssertionError|TypeError|ReferenceError|ValueError|SyntaxError|NameError|KeyError)\b"
    r"|^\s*(?:---\s*)?FAIL\b|^\s*FAILED\s*(?:\(|:|tests?[/\\])|^\s*tests?\s+failed\b",
    re.IGNORECASE | re.MULTILINE)


# A check that stops because the test or browser tool it imports is not installed where it ran never tested anything.
# Seen in a benchmark run: the model's own browser test stopped at `import playwright` in a shell with no Playwright,
# and the run ended "the latest check failed" with a page that passed every grader check. Only test and browser tools
# count: a package the work itself needs (`requests`) or a module of the project is a real failure.
_MISSING_TEST_TOOL = re.compile(
    r"""No module named ['"]?(?P<py>playwright|selenium|pyppeteer|pytest|splinter)\b"""
    r"""|Cannot find (?:module|package) ['"](?P<js>@playwright/test|playwright(?:-core)?|puppeteer(?:-core)?|jsdom|"""
    r"""happy-dom|mocha|jest|vitest|chai|cypress|selenium-webdriver)['"/]""",
    re.IGNORECASE)


# A check whose program is not on the PATH where it ran, or whose script file is not where the command named it, never
# started. Seen in a benchmark run: `node _verify_game_logic.js` ran in a shell with no node ("sh: 1: node: not
# found"), and `python _verify.py` named the script at the workspace root while it was under artifacts/ ("can't open
# file ... No such file"). Both runs ended "the latest check failed" over work that passed every grader check, and in
# the second the same script then passed twice from the right path. Only the program or script the command itself
# starts counts: a module the work imports, or a file the script opens, is a real failure.
_PROGRAM_MISSING = re.compile(
    r"^sh: \d+: (?P<a>[\w.+-]+): not found\b"
    r"|^(?:/bin/\w+: )?(?:line \d+: )?(?P<b>[\w.+-]+): command not found\b"
    r"|'(?P<c>[\w.+-]+)' is not recognized as an internal or external command"
    r"|The term '(?P<d>[\w.+-]+)' is not recognized as (?:the )?name of a cmdlet",
    re.IGNORECASE | re.MULTILINE)
_SCRIPT_MISSING = re.compile(
    r"""can't open file '(?P<py>[^'\n]+)': \[Errno 2\] No such file or directory"""
    r"""|^Error: Cannot find module '(?P<js>[^'\n]+\.(?:js|mjs|cjs|ts))'""",
    re.IGNORECASE | re.MULTILINE)


# A program path with a space that the command did not quote: the shell cut it at the space and looked for a program
# named after the first piece. Seen in a benchmark run: `E:\My Work\.venv\Scripts\python.exe -c ...` failed with
# "'E:\My' is not recognized as an internal or external command", and the run ended "the latest check failed" over
# work that passed every grader check. Nothing ran, so it is not a check.
_CUT_PROGRAM = re.compile(
    r"'(?P<c>[^'\n]+)' is not recognized as an internal or external command"
    r"|The term '(?P<d>[^'\n]+)' is not recognized as (?:the )?name of a cmdlet"
    r"|^(?:/bin/)?(?:ba)?sh: (?:\d+: |line \d+: )?(?P<a>[^:\n]+?): (?:command )?not found\b",
    re.IGNORECASE | re.MULTILINE)


def _cut_program_path(command: str, result) -> bool:
    """Whether the command never started because its unquoted program path was cut at a space."""
    text = str(result or "")
    if _REAL_TEST_FAILURE.search(text):
        return False
    for segment in command_segments(command or "", split_or=True):
        start = segment.lstrip()
        if not start or start[0] in "\"'":
            continue
        for match in _CUT_PROGRAM.finditer(text):
            name = next(g for g in match.groups() if g).strip()
            if ("\\" in name or "/" in name) and start.startswith(name + " "):
                return True
    return False


def _started_programs(command: str) -> set:
    return {_segment_program(segment) for segment in command_segments(command or "", split_or=True)
            if segment.strip()} - {""}


def _program_missing(command: str, result) -> str:
    """The program the command starts that is not available where it ran, or ""."""
    text = str(result or "")
    if _REAL_TEST_FAILURE.search(text):
        return ""
    started = _started_programs(command)
    for match in _PROGRAM_MISSING.finditer(text):
        name = next(g for g in match.groups() if g)
        if name.lower().removesuffix(".exe") in started:
            return f"the program '{name}' is not available where the check ran"
    return ""


def _script_missing(command: str, result) -> bool:
    """Whether the command failed only because the script it starts is not at the path it gave."""
    text = str(result or "")
    if _REAL_TEST_FAILURE.search(text):
        return False
    named = {PurePath(word.strip("\"'")).name.lower() for word in re.split(r"\s+", command or "") if word}
    for match in _SCRIPT_MISSING.finditer(text):
        path = match.group("py") or match.group("js")
        if PureWindowsPath(path).name.lower() in named or PurePath(path).name.lower() in named:
            return True
    return False


def _environment_limit(result) -> str:
    """Why a check could not run here ("" when it ran): the sandbox refused to start a process, no browser could be
    started, or the test tool the check imports is not installed where it ran."""
    text = str(result or "")
    if _REAL_TEST_FAILURE.search(text):
        return ""
    if missing := _MISSING_TEST_TOOL.search(text):
        name = missing.group("py") or missing.group("js")
        return f"the test tool '{name}' is not installed where the check ran"
    if _SPAWN_BLOCKED.search(text):
        return "the sandbox did not allow a process to be started"
    # Access denied for a data file is not evidence of a browser-launch limit,
    # even if the traceback mentions Playwright elsewhere.
    targets = re.findall(r'''Access is denied:\s*['"]([^'"\n]+)['"]''', text, re.IGNORECASE)
    denied_browser = all(re.search(r'(?:chrome|chromium|msedge)(?:\.exe)?$', p, re.IGNORECASE) for p in targets)
    transport = re.search(r'playwright[/\\][^\n]*_transport\.py|puppeteer[^\n]*(?:launch|BrowserLauncher)', text, re.IGNORECASE)
    if (_BROWSER_LAUNCH.search(text)
            or (_ACCESS_DENIED.search(text) and denied_browser and (transport or (targets and _BROWSER_WORD.search(text))))):
        return "no browser could be started here"
    return ""


# The code handed to an interpreter on its command line (`node -e "..."`, `python -c "..."`). What it prints or
# names is not what the command is: `node -e "console.log('spawn test')"` is a snippet, not a test run. Seen in a
# benchmark run: a one-off snippet with a quoting mistake failed, the word "test" in its own output made it "the
# latest check", and the run ended NOT VERIFIED although the build and the program both ran cleanly afterwards.
_INLINE_CODE = re.compile(
    r"""^(?P<head>\s*(?:"[^"]*[\\/]|\S*[\\/])?(?:node|nodejs|deno|bun|python[\d.]*|py|ruby|perl|php)(?:\.exe)?"?"""
    r"(?:\s+-{1,2}[\w-]+)*?\s+(?:-e|-p|--eval|--print|-c|-r))(?:\s.*)?$",
    re.IGNORECASE | re.DOTALL)


# Inline code that starts a real test runner, or imports a test module (`python -c "import test_app"`), is still a
# test run.
_INLINE_TEST_RUNNER = re.compile(
    r"\b(?:pytest|unittest)\.main\b|\bimport\s+(?:test_\w+|\w+_tests?)\b|\bfrom\s+(?:test_\w+|\w+_tests?)\s+import\b"
    r"""|\brequire\(\s*['"][^'"]*(?:[./\\]test_|\.test\.|\.spec\.)[^'"]*['"]""")


def _without_inline_code(segment: str) -> str:
    match = _INLINE_CODE.match(segment or "")
    if not match or _INLINE_TEST_RUNNER.search(segment):
        return segment
    return match.group("head")


# PowerShell's file-exists test. Seen in a benchmark run: `if (Test-Path .venv) { Remove-Item ... }; python -m venv
# .venv` failed on a syntax error, and the word "Test" made the whole setup command "the latest check".
_FILE_TEST_WORD = re.compile(r"\btest-path\b", re.IGNORECASE)


def _is_check_run(command: str) -> bool:
    """Whether a shell command is a check: no command at all means a dedicated check tool, which is."""
    if not (command or "").strip():
        return True
    return any(_CHECK_COMMAND.search(_FILE_TEST_WORD.sub(" ", _without_inline_code(segment)))
               for segment in command_segments(command, split_or=True)
               if segment.strip() and _segment_program(segment) not in _FILE_COMMANDS)


# Running the program the run itself wrote is the plainest way to see whether it works, whatever the
# command is called: `python main.py` crashing is a failed check, `type main.py` failing is not.
_RUNNER = (r"(?:python[\d.]*|py|node|nodejs|deno|bun|ruby|php|perl|bash|sh|pwsh|powershell|java|dotnet|"
           r"go\s+run|cargo\s+run|ts-node|tsx)")


# A file named inside inline code (`powershell -Command "Get-Content report.html ..."`, `python -c "open('a.json')"`)
# is read by that code, not run. Seen in a benchmark run: a PowerShell one-liner that pulled the rows out of the page
# the run wrote failed on a path, and the finished page was reported as a failed check.
_INLINE_FLAG = re.compile(r"\s(?:-c|-e|-p|--eval|--print|-command|-encodedcommand|-ec)(?=\s|$)", re.IGNORECASE)


def _runs_a_written_file(command: str, written) -> bool:
    for path in written or []:
        name = PurePath(str(path)).name
        if not name:
            continue
        # A lookahead, so every interpreter on the line is tried: `bash -c "python app.py"` runs app.py.
        pattern = rf"(?=(?<![\w.-]){_RUNNER}(?![\w-])([^&|;\n]*?)(?<![\w.-]){re.escape(name)}(?![\w-]))"
        for match in re.finditer(pattern, command or "", re.IGNORECASE):
            if not _INLINE_FLAG.search(match.group(1)):
                return True
    return False


# Files whose change is worth a look at the running result: code, pages and styles. Notes, data files and tests are not.
_RUNNABLE_SUFFIXES = CODE_SUFFIXES | {".html", ".htm", ".css", ".mjs", ".cjs", ".sh"}


def _local_page(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        parsed.port
    except ValueError:
        return False
    return ((parsed.scheme == 'file' and parsed.hostname in (None, '', 'localhost'))
            or (parsed.scheme in ('http', 'https')
                and parsed.hostname in ('localhost', '127.0.0.1', '::1')))


class EditCheckReminder:
    """An after-edit reminder to run what was just written, not another round of writing.

    A run that keeps writing files without once running or opening them finds the faults only at the end, when
    each costs a rewrite. Once `after` different code or page files have changed with nothing run or opened in
    between, the next tool result carries one short reminder (at most `limit` per run). Running any check, any
    file this run wrote, or a local page clears the count. Tests, scratch files and non-code files never count,
    and nothing is said while a file is still being written in parts."""

    def __init__(self, after: int = 3, limit: int = 3, workspace: str = ""):
        self.after, self.limit, self.workspace = max(0, int(after)), max(0, int(limit)), workspace
        self.changed: dict = {}
        self.sent = 0

    def _counts(self, path: str) -> bool:
        local = PurePath(path)
        if self.workspace:
            try:
                local = local.relative_to(self.workspace)
            except ValueError:
                pass
        return (local.suffix.lower() in _RUNNABLE_SUFFIXES and not _is_test_path(str(local))
                and not _is_scratch_path(str(local)))

    def _ran(self, name: str, args: dict, result: str, run_workspace: str = '') -> bool:
        text = str(result or "")
        if (text.lstrip().lower().startswith(('error:', 'blocked:', 'escalation_request'))
                or _RUN_FAILED_RE.search(text) or _REAL_TEST_FAILURE.search(text)):
            return False
        if name == "check_app":
            return ': smoke test passed' in text.splitlines()[0].lower() if text.splitlines() else False
        if name == "execute_shell":
            command = str(args.get("command") or "")
            return bool(command.strip() and not _is_probe(command)
                        and (_is_check_run(command) or any(
                            _runs_script(command, path, run_workspace or self.workspace)
                            for path in self.changed.values())))
        return name == 'browse_page' and any(_local_page(str(args.get(k) or '')) for k in ('url', 'path'))

    def after_tool(self, name: str, args: dict, result: str, *, mutated: bool, path: str = "",
                   partial: bool = False, can_check_app: bool = False, failed: bool = False,
                   run_workspace: str = '') -> str:
        """The reminder to append to this tool's result, or ""."""
        if not self.after or not self.limit:
            return ""
        if not failed and self._ran(name, args, result, run_workspace):
            self.changed.clear()
            return ""
        if mutated and path and self._counts(path):
            canonical = PurePath(path)
            if self.workspace and not canonical.is_absolute():
                canonical = PurePath(self.workspace) / canonical
            self.changed[_file_key(str(canonical))] = str(canonical)
        if len(self.changed) < self.after or self.sent >= self.limit or partial:
            return ""
        count = len(self.changed)
        names = [PurePath(p).name for p in self.changed.values()][-4:]
        self.sent += 1
        self.changed.clear()
        how = ("use check_app on a page or script, or run it" if can_check_app else "run it or open the page")
        return (f"You have changed {count} files (latest: {', '.join(names)}) since you last ran or opened anything. "
                f"Before writing more, {how} through its real entry point, look at what it actually does "
                "(for a page, use its main controls), and fix what is wrong.")


# What a script says when it was run in the wrong place: a browser file started under Node or Python (no `document`, no
# `window`), or an ES module started as a plain script. The file may be fine where it belongs, so that run says
# nothing about it. Only a run of a file the run wrote, with no check word in the command, is read this way: a
# failing test or check script is still a failure.
_WRONG_PLACE = re.compile(
    r"\b(?:document|window|navigator|localStorage|sessionStorage|alert|confirm|Image|Audio|HTMLElement|"
    r"requestAnimationFrame|XMLHttpRequest|customElements|MutationObserver|ResizeObserver|IntersectionObserver|"
    r"AudioContext|CanvasRenderingContext2D)\s+is not defined"
    r"|Cannot use import statement outside a module|Unexpected token 'export'"
    r"|require is not defined in ES module scope|ERR_REQUIRE_ESM|ERR_UNKNOWN_FILE_EXTENSION"
    r"|name '(?:document|window|navigator)' is not defined", re.IGNORECASE)
_TRACEBACK = re.compile(r"Traceback \(most recent call last\)|^\s*(?:\w+\.)*\w*(?:Error|Exception)\b", re.MULTILINE)
# `cd "C:\long\path" &&` in front of the command says where, not what.
_CD_PREFIX = re.compile(r"""^\s*(?:cd|chdir|pushd)\s+(?:/d\s+)?(?:"[^"]*"|'[^']*'|\S+)\s*(?:&&|;|&)\s*""", re.IGNORECASE)


# The wrapper a tool result is delivered in, and the exit line the shell appends: neither says what went wrong.
_RESULT_WRAPPER = re.compile(r"<<<(?:EXTERNAL_UNTRUSTED_CONTENT[^\r\n]*?|END_UNTRUSTED_CONTENT)>>>")
_EXIT_LINE = re.compile(r"^(?:command exited with status \d+\.?|exit(?:ed)? (?:code|status)[: ]+\d+\.?)$", re.IGNORECASE)
_ERRORISH = re.compile(r"error|exception|fail|not recognized|not found|cannot|can't|no such|denied|refused|timed out|assert|ENOENT", re.IGNORECASE)


def _error_line(result) -> str:
    """The one line of a failed check's output that says what went wrong, on a single line and shortened.

    The last line that reads like an error, else the last line at all. The result's own wrapper and the shell's exit line are
    left out, since they only say that something failed."""
    lines = [" ".join(line.split()) for line in _RESULT_WRAPPER.sub("", str(result or "")).splitlines()]
    lines = [line for line in lines if line and not _EXIT_LINE.match(line)]
    if not lines:
        return ""
    return next((line for line in reversed(lines) if _ERRORISH.search(line)), lines[-1])[:140]


def _command_core(command: str) -> str:
    """The command without the `cd <folder> &&` in front of it (up to two of them)."""
    text = (command or "").strip()
    for _ in range(2):
        stripped = _CD_PREFIX.sub("", text, count=1)
        if stripped == text or not stripped.strip():
            break
        text = stripped
    return text


def _wrong_place_failure(command: str, result: str, written) -> bool:
    """A run of a written file that failed only because it was started where it does not belong."""
    return (bool(_WRONG_PLACE.search(str(result)))
            and _runs_a_written_file(command, written)
            and not _is_check_run(command))


def _and_segments(command: str) -> list[tuple[str, bool]] | None:
    """The `&&` steps of a command, each with whether it pipes outside quotes; None for `;`, `||` or a lone `&`."""
    segments, current, quote, piped, i = [], [], "", False, 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif command.startswith("&&", i):
            segments.append(("".join(current).strip(), piped))
            current, piped, i = [], False, i + 2
            continue
        elif command.startswith("||", i) or ch in ";&\r\n`":
            return None
        elif ch == "|":
            piped = True
        current.append(ch)
        i += 1
    if quote:
        return None
    segments.append(("".join(current).strip(), piped))
    return segments


def _file_grep_count(segment: str) -> bool:
    """`grep -c PATTERN FILE...`: a count of lines in files, which exits 1 when it counts none."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words or PurePath(words[0]).name not in {"grep", "egrep", "fgrep"}:
        return False
    flags = [w for w in words[1:] if w.startswith("-")]
    operands = [w for w in words[1:] if not w.startswith("-")]
    counts = any(w == "--count" or (not w.startswith("--") and "c" in w[1:]) for w in flags)
    # -e/-f take the pattern as a flag argument; keep the rule to the plain form.
    return counts and len(operands) >= 2 and not any(w in {"-e", "-f", "--regexp", "--file"} for w in flags)


def _zero_count_stop(command: str, result: str) -> bool:
    """An `&&` chain that stopped only because a file grep counted no matching lines.

    grep exits 1 when nothing matches, so `npm run build && node app.js && grep -c 'require(' app.js` ends with
    status 1 after the build and the run both passed. Seen in a test run: the count was the expected 0, the failure
    stayed "the latest check" to the end and a correct build was reported not verified. Only a count read from files
    qualifies: a count of a piped check (`npm test | grep -c passing`) printing 0 can mean the check never passed."""
    text = str(result or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not _OUTPUT_WRAPPER.fullmatch(ln.strip())]
    if len(lines) < 2 or lines[-2] != "0" or not re.fullmatch(r"Command exited with status 1\.?", lines[-1]):
        return False
    if _TRACEBACK.search(text) or re.search(r"^\s*(?:npm\s+)?(?:ERR!|Error:)", text, re.MULTILINE):
        return False
    segments = _and_segments(str(command or ""))
    if not segments or len(segments) < 2:
        return False
    counts = [not piped and _file_grep_count(step) for step, piped in segments]
    # A grep -c fed by a pipe could be counting a check's output; then the 0 is not read from a file.
    piped_counts = any(piped and "grep" in step and re.search(r"\s(?:-\w*c\w*|--count)\b", step)
                       for step, piped in segments)
    return any(counts) and not piped_counts


# A lone `&` (cmd.exe's "then run this too", not `&&`, `2>&1` or `>&`) outside quotes.
_LONE_AMPERSAND = re.compile(r"(?<![&>])&(?![&>0-9])")
_DIAGNOSTIC_PROGRAMS = frozenset({"dir", "ls", "type", "cat", "echo", "pwd", "where", "which",
                                  "get-childitem", "get-content"})


def _without_trailing_clause(text: str) -> str:
    """Drop only a simple diagnostic trailer, never another check or arbitrary executable."""
    for match in _LONE_AMPERSAND.finditer(text):
        before = text[:match.start()]
        if before.count('"') % 2 == 0 and before.count("'") % 2 == 0:
            tail = text[match.end():].strip()
            # Be conservative about pipelines, further sequencing, substitutions and escapes:
            # passing the first command cannot prove that any later real work succeeded.
            if (_segment_program(tail) in _DIAGNOSTIC_PROGRAMS
                    and not re.search(r"[&|;\r\n`^$%!()]", tail)):
                return before.strip()
            return text
    return text


# A test script the run wrote for itself (`node battle_test.js`) usually ends with its own pass line, not a runner summary with
# counts, so detect_verdict reads it as unknown and the run ended "exercised ... no test run passed" over a battle test that
# passed. The line has to name tests or checks and say they passed; anything that looks like a failure anywhere in the output
# keeps it unknown.
_OWN_PASS_LINE = re.compile(
    r"^[^\w?\r\n]*(?:all\s+)?(?:tests?|checks?|assertions?|specs?|e2e(?:\s+tests?)?)\s*[:=-]?\s*(?:all\s+)?"
    r"(?:passed|succeeded|successful|ok)[.!✓✅]*$", re.IGNORECASE)
_FAILURE_WORDS = re.compile(
    r"\b(?:fail(?:ed|ure|ures|s)?|errors?|exceptions?|traceback|assertionerror|skipped|incomplete|"
    r"not\s+(?:ok|passed|verified|successful|run|tested))\b", re.IGNORECASE)
_ZERO_TESTS = re.compile(r"\b(?:0\s+(?:tests?|checks?|assertions?|specs?)|no\s+(?:tests|checks|assertions|specs)\s+ran)\b", re.IGNORECASE)
_OUTPUT_WRAPPER = re.compile(
    r"(?:<<<EXTERNAL_UNTRUSTED_CONTENT\b.*>>>|<<<END_UNTRUSTED_CONTENT>>>|Command exited with status 0\.?)",
    re.IGNORECASE)


def _own_script_ran(command: str, written, workspace: str) -> bool:
    """Require one literal script invocation, optionally preceded by directory changes.

    A basename appearing in an echo, inline program, another directory, pipeline
    or compound command is not evidence that the run's written script passed.
    """
    chain = _check_chain(command, original=False)
    if not chain:
        return False

    def absolute(path):
        return posixpath.isabs(path) or bool(re.match(r"^[A-Za-z]:/", path))

    cwd = workspace.replace("\\", "/")
    for words in chain[:-1]:
        if words[0].lower() not in {"cd", "chdir", "pushd"}:
            return False
        args = words[1:]
        if args[:1] == ["/d"]:
            args = args[1:]
        if len(args) != 1:
            return False
        directory = args[0].replace("\\", "/")
        if not absolute(directory) and not cwd:
            return False
        cwd = posixpath.normpath(directory if absolute(directory) else posixpath.join(cwd, directory))
    words = chain[-1]
    program = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if not re.fullmatch(r"python[\d.]*|py|node|nodejs|bun|ruby|php|perl|bash|sh|ts-node|tsx|deno|go|java|dotnet|pwsh|powershell", program):
        return False
    args = words[1:]
    if program in {"go", "deno"}:
        if args[:1] != ["run"]:
            return False
        args = args[1:]
    elif program in {"pwsh", "powershell"}:
        while args and args[0].lower() in {"-noprofile", "-noninteractive"}:
            args = args[1:]
        if not args or args[0].lower() != "-file":
            return False
        args = args[1:]
    while args and args[0] in {"-u", "-B", "-E", "-s", "-S", "--no-warnings"}:
        args = args[1:]
    if (not args or args[0].startswith("-")
            or any(arg in {"--help", "-h", "--version", "-V", "--collect-only", "--list-tests"} for arg in args[1:])):
        return False
    script = args[0].replace("\\", "/")
    if re.search(r"[*?\[\]{}~]", script + cwd):
        return False
    if not absolute(script):
        if cwd:
            script = posixpath.join(cwd, script)
        else:
            # Legacy states lack a workspace. Accept only a bare filename,
            # never a path that could name another directory's copy.
            return ("/" not in script and sum(
                posixpath.basename(str(path).replace("\\", "/")) == script for path in written or []) == 1)
    script = posixpath.normpath(script)
    for path in written or []:
        target = str(path).replace("\\", "/")
        if not absolute(target):
            if not workspace:
                continue
            target = posixpath.join(workspace.replace("\\", "/"), target)
        if script == posixpath.normpath(target):
            return True
    return False


def _own_script_passed(command: str, result: str, written, workspace: str = "") -> bool:
    """Whether the run's own test script ran and ended on a clear pass line with no failure anywhere in its output."""
    if not command or not _own_script_ran(command, written, workspace):
        return False
    text = str(result or "")
    # Inspect the complete output before removing transport wrappers. A line
    # prefixed '[agent8088]' or resembling a wrapper can still contain a failure.
    if (_FAILURE_WORDS.search(text) or _ZERO_TESTS.search(text) or _RUN_FAILED_RE.search(text)
            or re.search(r"Command exited with status (?!0\b)-?\d+|timed out|cancelled|canceled", text, re.IGNORECASE)):
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not _OUTPUT_WRAPPER.fullmatch(ln.strip())]
    return any(_OWN_PASS_LINE.fullmatch(ln) for ln in lines[-3:])


_ENV_PREFIX = re.compile(r"^(?:[a-z_][a-z0-9_]*=\S*\s+)+")


# Programs that only filter or page the output of the check in front of them.
_OUTPUT_FILTERS = frozenset({"grep", "egrep", "fgrep", "tail", "head", "sed", "awk", "cat", "less", "more", "sort",
                             "uniq", "wc", "tee", "findstr", "select-string", "out-string", "select-object", "cut"})
_PASS_SIGNAL = re.compile(
    r"\b[1-9]\d*\s+(?:tests?\s+|checks?\s+)?passed\b|^\s*OK(?:\s*\(|\s*$)|\b([1-9]\d*)\s*/\s*\1\b(?:\s+(?:passed|ok|tests?|checks?))?",
    re.IGNORECASE | re.MULTILINE)
_ZERO_FAILED = re.compile(r"\b0\s+(?:failed|failures?|errors?)\b|\bfailed\s*[:=]\s*0\b|\berrors?\s*[:=]\s*0\b",
                          re.IGNORECASE)


def _check_before_filters(command: str) -> str:
    """The check a command runs, without the output filters piped after it, or "" when anything else follows a pipe."""
    pieces = re.split(r"(?<!\|)\|(?!\|)", str(command or ""))
    for piece in pieces[1:]:
        words = piece.split()
        if not words or PurePath(words[0]).stem.lower() not in _OUTPUT_FILTERS:
            return ""
    head = " ".join(pieces[0].split())
    head = re.sub(r"\s+2>&1$", "", head)
    return head.lower() if "&&" not in head and ";" not in head and "||" not in head else ""


def _same_check_filtered(failed: str, rerun: str) -> bool:
    """`rerun` runs the very check `failed` ran, and at least one of them pipes it through an output filter."""
    if not failed or not rerun or "|" not in str(failed) + str(rerun):
        return False
    first, second = _check_before_filters(failed), _check_before_filters(rerun)
    return bool(first) and first == second and _is_check_run(first)


def _output_reports_pass(result: str) -> bool:
    """Output that says tests passed and shows no failure, error or empty run anywhere."""
    text = _ZERO_FAILED.sub(" ", str(result or ""))
    if (not text.strip() or _FAILURE_WORDS.search(text) or _REAL_TEST_FAILURE.search(text) or _ZERO_TESTS.search(text)
            or _RUN_FAILED_RE.search(text) or _TRACEBACK.search(text)):
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not _OUTPUT_WRAPPER.fullmatch(ln.strip())]
    return bool(_PASS_SIGNAL.search(text)) or any(_OWN_PASS_LINE.fullmatch(ln) for ln in lines[-3:])


def _same_command(a: str, b: str) -> bool:
    """Whether `b` is the command `a` that failed, run again.

    `b` may also be `a` without a clause tacked on after a lone `&`: in cmd.exe the exit status of
    `check & dir x` is that of `dir x`, so the check can look failed while it passed. The other way round
    does not count: `check & echo done` says nothing about `check`."""
    if not a:
        return False
    first, second = " ".join(str(a).split()).lower(), " ".join(str(b).split()).lower()
    if first == second or (bool(second) and _without_trailing_clause(first) == second):
        return True
    # A check that failed with settings in front of it (`BUILD_FAST=1 python build.py`) is settled by the plain
    # command passing: that is the fuller check. A setting added to the rerun does not count the other way round.
    plain = _ENV_PREFIX.sub("", first)
    return bool(second) and plain != first and plain == second


# Output thrown away (`2>nul`, `>/dev/null`) leaves a command's exit status as it was, so it does not change what a
# rerun proves. Only these exact sinks are dropped; any other redirection still makes the chain unreadable.
_NULL_SINK = re.compile(r"\s+[12]?>\s*(?:nul|/dev/null)(?=\s|$|&)", re.IGNORECASE)
# Leftovers a rerun may clear first (`del server.log && python run_e2e.py`). Deleting code, tests or data could make a
# failing check pass without fixing anything, so only these kinds of file are accepted.
_CLEANUP_SUFFIXES = frozenset({".log", ".pid", ".tmp", ".out", ".lock"})
_CLEANUP_PROGRAMS = frozenset({"del", "erase", "rm"})


def _cleanup_step(words: list[str]) -> bool:
    """`del /f /q server.log server.pid` or `rm -f out.log`: removes only leftovers, so it cannot fake a pass."""
    if words[0].lower() not in _CLEANUP_PROGRAMS:
        return False
    targets = [word for word in words[1:] if not re.fullmatch(r"/[a-z]|-[a-z]+", word, re.IGNORECASE)]
    return bool(targets) and all(PurePath(target).suffix.lower() in _CLEANUP_SUFFIXES and "*" not in target
                                 and "?" not in target for target in targets)


def _check_chain(command: str, *, original: bool) -> list[list[str]] | None:
    """Parse only an AND chain; unfamiliar shell syntax supplies no retry evidence.

    Do not interpret or execute shell/Python text. Preserve quoted arguments and
    path case. A failed original may have the known Windows `| head -1` mistake;
    a successful retry must propagate every check's exit status itself.
    """
    if not command or re.search(r"[`$%!^\r\n]|\\[\"']", command):
        return None
    command = _NULL_SINK.sub("", command)
    parts, current, quote, i = [], [], "", 0
    while i < len(command):
        ch = command[i]
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            current.append(ch)
        elif command[i:i + 4] == "2>&1":
            current.append(" ")
            i += 3
        elif command[i:i + 2] == "&&":
            parts.append("".join(current))
            current = []
            i += 1
        elif ch in "&|;<>#()\\":
            # Backslashes in unquoted Windows paths are literal, except the
            # shell's escaped metacharacters, which this parser cannot prove.
            if ch == "\\" and i + 1 < len(command) and command[i + 1] not in "\"'&|;<>#() ":
                current.append(ch)
            elif original and ch == "|" and re.fullmatch(r"\|\s*head\s+-1\s*", command[i:]):
                break
            else:
                return None
        else:
            current.append(ch)
        i += 1
    if quote:
        return None
    parts.append("".join(current))
    result = []
    for part in parts:
        try:
            lexer = shlex.shlex(part, posix=False)
            lexer.whitespace_split, lexer.commenters = True, ""
            words = list(lexer)
        except ValueError:
            return None
        if not words:
            return None
        # cmd.exe treats single quotes as filename characters, unlike POSIX
        # shells. Without a known shell, that spelling is ambiguous.
        if any(word.startswith("'") for word in words):
            return None
        result.append([word[1:-1] if word[:1] in {"'", '"'} and word[-1:] == word[:1]
                       else word for word in words])
    return result


def _syntax_targets(words: list[str]) -> tuple[tuple[str, str], ...] | None:
    """Recognize specific syntax checks, including Node mistakenly given Python.

    Inline Python is accepted only for the exact import-and-parse expression,
    never for a conditional, caught exception, early exit, or mocked parser.
    """
    program, args = words[0].lower().removesuffix(".exe"), words[1:]
    if program == "node" and len(args) == 2 and args[0] == "--check":
        kind = "python-parse" if args[1].endswith((".py", ".pyw")) else "node-syntax"
        return ((kind, args[1]),) if not args[1].startswith("-") else None
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?|py", program):
        return None
    if len(args) >= 3 and args[:2] == ["-m", "py_compile"]:
        targets, kind = args[2:], "python-compile"
    elif len(args) == 2 and args[0] == "-c":
        try:
            tree = ast.parse(args[1])
            target = tree.body[1].value.args[0].func.value.args[0].value
            if not isinstance(target, str):
                return None
            expected = ast.parse(f"import ast; ast.parse(open({target!r}).read())")
            if ast.dump(tree) != ast.dump(expected):
                return None
            targets, kind = [target], "python-parse"
        except (SyntaxError, ValueError, IndexError, AttributeError, TypeError, RecursionError):
            return None
    else:
        return None
    return tuple((kind, t) for t in targets) if all(
        t.endswith((".py", ".pyw")) and not t.startswith("-") for t in targets) else None


def _revised_command(failed: str, rerun: str) -> bool:
    """A supported edited check must retain every check target and its scope.

    Word overlap cannot establish this: an echo, test filter or `|| true` can
    retain all the words without checking the failed work. Compare ordered
    check signatures instead, and leave ambiguous rewrites visibly unresolved.
    """
    before, after = _check_chain(failed, original=True), _check_chain(rerun, original=False)
    if before is None or after is None:
        return False

    def signature(chain):
        steps, has_check = [], False
        for words in chain:
            program = words[0].lower()
            if program in {"echo", "dir", "ls", "pwd"} or _cleanup_step(words):
                continue
            targets = _syntax_targets(words)
            if targets:
                steps.extend(targets)
                has_check = True
            elif program in {"cd", "chdir", "pushd"}:
                args = words[1:]
                if args[:1] == ["/d"]:
                    args = args[1:]
                if len(args) != 1:
                    return None
                steps.append(("cwd", args[0]))
            elif _is_check_run(" ".join(words)) and not _is_probe(" ".join(words)):
                steps.append(("command", tuple(words)))
                has_check = True
            else:
                return None
        return steps if has_check else None

    first, second = signature(before), signature(after)
    return (first is not None and second is not None and len(first) == len(second)
            and all(a == b or (a[0] == "python-parse" and b[0] == "python-compile" and a[1] == b[1])
                    for a, b in zip(first, second)))


def _file_key(path: str) -> str:
    import os
    import posixpath
    key = posixpath.normpath(str(path).replace("\\", "/"))
    return key.lower() if os.name == "nt" or (len(key) > 1 and key[1] == ":") else key


def _check_covers(checked: str, path: str) -> bool:
    """Whether a check of `checked` (a page, a script, or the folder a page sits in) is a check of the file `path`.

    check_app can be pointed at a folder; the page inside is then what it loaded, so a later pass on that page settles it."""
    first, second = _file_key(checked), _file_key(path)
    if first == second:
        return True
    return not PurePath(first).suffix and second.startswith(first.rstrip("/") + "/")


def _blank(goal: str = "", workspace: str = "") -> dict:
    return {
        "version": VERSION,
        "goal": _text(goal),
        "workspace": _text(workspace),
        "operations": [],
        "checklist": [
            {"name": "Inspect the current state", "status": "pending"},
            {"name": "Complete the requested work", "status": "pending"},
            {"name": "Verify changed work", "status": "not_needed"},
        ],
        "evidence": [],
        "mutation_count": 0,
        "request_mutation_start": 0,
        "verification": "not_needed",
        "verification_requested": False,
        "verification_requests": 0,
        "untested_changes": [],
        "written_paths": [],
        "reference_paths": [],
        "tests_requested": False,
        "passed_checks": 0,
        "env_limits": [],
        "check_failing": False,
        "failing_check": "",
        "failing_nudges": 0,
        "subgoals_built": False,
        "unmet_checks": [],
        "partial_files": [],
        "research_used": False,
        "grounding_asked": False,
        "smoke_notes": [],
        "smoke_failures": 0,
        "smoke_checked": {},
        "smoke_passed_at": {},
        "inspected_by_page_check": None,
        "smoke_unverified": {},
        "backend_asked": [],
        "backend_check": {},
        "weak_secret_asked": False,
        "smoke_asked": [],
        "consecutive_setbacks": 0,
        "stalled": False,
        "replan_requested": False,
        "look_seen_at": None,
        "look_asked_at": None,
        "look_asks": 0,
        "message_count": 0,
    }


# The line that names what failed (a failing test, an exception, an assertion), not the summary or the exit status.
_FAILURE_LINE = re.compile(r"\bFAILED\b|\bERROR\b|\w*(?:Error|Exception)\b|\bassert(?:ion)?\b|\bpanicked\b|\berror(?:\[|:)",
                           re.IGNORECASE)


class TrajectoryState:
    """Mutates one JSON-serializable session dictionary in place.

    It records only controller-observed facts. Full arguments and tool output
    remain in the transcript, avoiding another secret-bearing copy of them.
    """

    def __init__(self, state: dict | None, goal: str = "", message_count: int = 0,
                 workspace: str = ""):
        self.data = state if isinstance(state, dict) else {}
        self._normalise(goal, message_count, workspace)
        # Files present when this request started (path -> size, mtime). Kept on the
        # object, not in the saved state: it describes this call only.
        self.start_files: dict | None = None

    def _normalise(self, goal: str, message_count: int, workspace: str) -> None:
        if not isinstance(self.data.get("operations"), list):
            self.data.clear()
            self.data.update(_blank(goal, workspace))
        elif self.data.get("version") not in {1, VERSION}:
            self.data.clear()
            self.data.update(_blank(goal, workspace))
        elif self.data.get("version") == 1:
            upgraded = _blank(self.data.get("goal", goal), workspace)
            upgraded.update(self.data)
            upgraded["version"] = VERSION
            self.data.clear()
            self.data.update(upgraded)
        for key, value in _blank().items():
            self.data.setdefault(key, deepcopy(value))
        if workspace:
            self.data["workspace"] = _text(workspace)
        previous_count = int(self.data.get("message_count") or 0)
        unresolved = (self.data.get("verification") == "pending" or any(
            op.get("status") in {"running", "blocked", "failed", "unknown"}
            for op in self.data["operations"]
        ))
        if goal and (not self.data.get("goal") or (message_count > previous_count and not unresolved)):
            self.data.clear()
            self.data.update(_blank(goal, workspace))
        elif message_count > previous_count:
            # Unresolved state carries over to the next request; the reminder
            # budget is per request and must not, or the session goes silent.
            self.data["verification_requests"] = 0
            self.data["request_mutation_start"] = self.mutation_count()   # changes before this point belong to earlier requests
            self.data["unmet_checks"] = []
            self.data["smoke_failures"] = 0
            self.data["failing_nudges"] = 0
            # The old request's parts and smoke notes describe work the person
            # has moved on from: carrying them over nudges the new request about
            # the old one and stamps stale notes on its answer.
            self.data["subgoals_built"] = False
            self.data["checklist"] = [step for step in self.data.get("checklist", [])
                                      if not str(step.get("name", "")).startswith(SUBGOAL_PREFIX)]
            self.data["smoke_notes"] = []
            self.data["smoke_checked"] = {}
            self.data["smoke_passed_at"] = {}
            self.data["smoke_output"] = {}
            self.data["smoke_unverified"] = {}
            self.data["weak_secret_asked"] = False
            self.data["smoke_asked"] = []
            self.data["backend_check"] = {}
            self.data["grounding_asked"] = False
            self.data["look_asked_at"] = None
            self.data["look_asks"] = 0
            self.data["work_not_started"] = False
        self.data["message_count"] = message_count
        for operation in self.data["operations"]:
            if operation.get("status") == "running":
                operation["status"] = "unknown"

    def before_tool(self, name: str) -> dict:
        operation = {"tool": _text(name), "status": "running"}
        self.data["operations"].append(operation)
        del self.data["operations"][:-MAX_OPERATIONS]
        return operation

    def after_tool(self, operation: dict, result: str, *, failed: bool,
                   blocked: bool, mutated: bool, verdict: str = "unknown",
                   path: str = "", command: str = "", existed: bool = False,
                   partial_path: str = "", written_to: str = "", reference: bool = False,
                   display_filter=None) -> None:
        operation["status"] = "blocked" if blocked else "failed" if failed else "done"
        if (operation["tool"] == "check_app" and path and not blocked
                and any(phrase in str(result) for phrase in ("asked the server for", "calls a local service",
                                                            "service it could not reach, not verified"))):
            # Manual check_app calls must retain the same caveat as completion smoke checks.
            # Read the full result before operation summaries are clipped.
            self.note_backend_asked(path)
        if operation["status"] == "done" and (
                operation["tool"] in RESEARCH_TOOLS
                or (operation["tool"] == "execute_shell" and re.search(r"https?://", command or ""))):
            self.data["research_used"] = True
        operation["result"] = _text(result)
        operation["verdict"] = verdict if verdict in {"passed", "failed"} else "unknown"
        if (operation["verdict"] == "unknown" and operation["status"] == "done" and operation["tool"] == "execute_shell"
                and _own_script_passed(command, result, self.data.get("written_paths"), self.data.get("workspace", ""))):
            operation["verdict"] = "passed"
        if operation["status"] == "done":
            self._set_step("Inspect the current state", "done")
            self.data["consecutive_setbacks"] = 0
            self.data["stalled"] = False
        else:
            self.data["consecutive_setbacks"] = int(self.data.get("consecutive_setbacks") or 0) + 1
        if mutated and path and operation["status"] == "done" and _is_code_path(path):
            changed = self.data.setdefault("changed_code", [])
            if path not in changed:
                changed.append(path)
                del changed[:-MAX_UNTESTED]
        if (mutated and path and operation["status"] == "done"
                and operation.get("tool") == "write_file" and self.data.get("partial_files")):
            # A later write to a file saved part-way is the continuation it was waiting for.
            name = _file_key(partial_path or path)
            self.data["partial_files"] = [p for p in self.data["partial_files"]
                                          if p.get("key", _file_key(p.get("path", ""))) != name]
        if mutated and path and operation["status"] == "done":
            references = self.data.setdefault("reference_paths", [])
            keys = {_file_key(path), _file_key(written_to)} - {""}
            references[:] = [p for p in references if _file_key(p) not in keys]
            if reference:
                references.extend(p for p in dict.fromkeys([path, written_to]) if p)
                del references[:-MAX_WRITTEN]
            # Where the work actually landed. The answer quotes this, because a
            # run whose writes were redirected into the sandbox workspace reads
            # as a false completion claim when the user checks the folder they
            # named and finds it empty.
            written = self.data.setdefault("written_paths", [])
            if path not in written:
                written.append(path)
                del written[:-MAX_WRITTEN]
            if written_to and written_to != path:
                # The path the agent asked for is not where the file is. Keep both,
                # so the end of the run can put a copy back where the user named.
                landed = self.data.setdefault("redirected_writes", [])
                if [path, written_to] not in landed:
                    landed.append([path, written_to])
                    del landed[:-MAX_WRITTEN]
        # Changing a file is not evidence that the failed check is fixed.
        # Keep the failure visible until a subsequent check actually passes,
        # including failures from checks that also modify the workspace.
        if operation["status"] == "done" and operation["verdict"] != "failed" and command:
            self._clear_unverified_run(command)
            if not _TRACEBACK.search(str(result)) and not _RUN_FAILED_RE.search(str(result)):
                # Evidence for a part of the request that asks for something to be run, not built.
                ran = self.data.setdefault("ran_commands", [])
                core = " ".join(command.split())[:300]
                if core not in ran:
                    ran.append(core)
                    del ran[:-MAX_RAN_COMMANDS]
        written_now = self.data.get("written_paths")
        probe_only = _is_probe(command) and not _REAL_TEST_FAILURE.search(str(result))
        failed = operation["verdict"] == "failed"
        limit = (_environment_limit(result) or _program_missing(command, result)) if failed else ""
        # A script that was not at the path the command gave never ran: not a check, and nothing the machine lacks.
        not_started = failed and not limit and (_script_missing(command, result)
                                                or _cut_program_path(command, result))
        if (limit and not probe_only
                and (_is_check_run(command) or _runs_a_written_file(command, written_now))):
            self._note_environment_limit(command, limit)
        elif (command and not _environment_limit(result)
              and (operation["verdict"] in {"passed", "failed"}
                   or (operation["status"] == "done" and not _TRACEBACK.search(str(result))
                       and not _RUN_FAILED_RE.search(str(result))))
              and not _SANDBOX_BLOCKED.search(str(result))):
            # The same check has now reached a result (passing or failing).
            # Do not leave an earlier 'could not run' note beside it.
            notes = self.data.get("env_limits") or []
            notes[:] = [n for n in notes if not (
                " ".join(str(n.get("command") or n.get("what") or "").split()) == " ".join(command.split())
                or _revised_command(n.get("command") or n.get("what"), command))]
        if (operation["verdict"] == "failed"
                and not limit
                and not not_started
                and (_is_check_run(command) or _runs_a_written_file(command, written_now))
                and not probe_only
                and not _SANDBOX_BLOCKED.search(str(result))
                and not _wrong_place_failure(command, result, written_now)
                and not _zero_count_stop(command, result)):
            self.data["check_failing"] = True
            what = (_command_core(command) or operation["tool"]).strip().replace("\n", " ")[:100]
            self.data["failing_check"] = _text(f"{what} -> {operation['result']}")[:200]
            # The shortened line above often runs out before the error does; keep what failed and why for the final note.
            # Filter before clipping: a shortened credential can no longer be matched by the redactor.
            display = display_filter or str
            self.data["failing_what"] = _text(display(_command_core(command) or operation["tool"]))[:100]
            self.data["failing_error"] = _error_line(display(result))
            self.data["failing_command"] = " ".join(command.split())
            self._note_failure_repeat(command, display(result))
            # The written files this run started: a clean run of any of them later settles the failure.
            self.data["failing_files"] = ([] if _is_check_run(command) else
                                         [PurePath(str(f)).name for f in written_now or []
                                          if _runs_a_written_file(command, [f])][:6])
            # Display notes are deliberately shortened. Keep the check target
            # separately so a long path cannot prevent its successful retry
            # from settling the failure.
            target = (re.match(r"^(.+?): smoke test FAILED\b", str(result or ""))
                      if operation["tool"] == "check_app" else None)
            self.data["failing_check_app_path"] = (path or target.group(1)) if target else ""
        elif operation["verdict"] == "passed":
            self.data["check_failing"] = False
            self.data["failing_check"] = ""
        elif (operation["status"] == "done" and operation["verdict"] != "failed" and command
                and self.data.get("check_failing")
                and not _TRACEBACK.search(str(result))
                and (_same_command(self.data.get("failing_command"), command)
                     or _revised_command(self.data.get("failing_command"), command))):
            # The very command that failed, or that command edited, has now run without failing.
            self.data["check_failing"] = False
            self.data["failing_check"] = ""
        elif (operation["status"] == "done" and operation["verdict"] != "failed" and command
                and self.data.get("check_failing") and self.data.get("failing_files")
                and not _TRACEBACK.search(str(result))
                and any(_runs_a_written_file(command, [name]) for name in self.data["failing_files"])):
            # The failure was a run of a file the run wrote; that file has now run again, exited cleanly and
            # printed no error, whatever else the command line said.
            self.data["check_failing"] = False
            self.data["failing_check"] = ""
            self.data["failing_files"] = []
        elif (operation["status"] == "done" and operation["verdict"] != "failed" and command
                and self.data.get("check_failing")
                and _same_check_filtered(self.data.get("failing_command"), command)
                and _output_reports_pass(result)):
            # The same check, read through a different filter: `python test_x.py | grep -A3 '^FAIL'` failed, and later
            # `python test_x.py | tail -25` printed only passes. Seen in a test run: the stale failure stayed "the latest
            # check" to the end and the answer said the work was incomplete after 65 of 65 checks passed.
            self.data["check_failing"] = False
            self.data["failing_check"] = ""
            self.data["failing_files"] = []
        if mutated:
            self.data["mutation_count"] = int(self.data.get("mutation_count") or 0) + 1
            self._set_step("Complete the requested work", "done")
            scratch = bool(path) and _is_scratch_path(path, self.data.get("workspace", ""))
            if not scratch:
                self.data["verification"] = "pending"
                self.data["inspected_by_page_check"] = None
                self.data["verification_requested"] = False
                self._set_step("Verify changed work", "pending")
                self._recheck_after_change()
        if operation["verdict"] == "passed":
            self.data["passed_checks"] = int(self.data.get("passed_checks") or 0) + 1
            passed = (_command_core(command) if command else "") or operation["tool"]
            self.data["last_passed_check"] = _text((display_filter or str)(" ".join(str(passed).split())))[:120]
            play_test = operation.get("tool") == "browser_test"
            if play_test:
                self.data["play_tested_at"] = self.mutation_count()
            self._settle_rechecks(play_test)
            self.data["evidence"].append({"tool": operation["tool"], "result": operation["result"]})
            del self.data["evidence"][:-MAX_EVIDENCE]
            # A passing test run after the last change verifies it, whether the work was still pending or had only been
            # read back or run since (inspected). Only pending counted before, so a read-back or a page check ahead of
            # the tests kept the level at "inspected" however many tests passed afterwards.
            if self.data.get("verification") in ("pending", "inspected"):
                self.data["verification"] = "verified"
                self.data["inspected_by_page_check"] = None
                self._set_step("Verify changed work", "done")
        elif ((self.needs_verification() or (self.data.get("verification") == "inspected"
                                            and self.data.get("inspected_by_page_check") == self.mutation_count()))
              and operation["status"] == "done" and operation["verdict"] != "failed"
              and not mutated and operation["tool"] in {"read_text", "execute_shell", "git_diff"}
              and self._touches_changed_work(operation["tool"], path, command)):
            self.data["verification"] = "inspected"
            self.data["inspected_by_page_check"] = None
            self._set_step("Verify changed work", "inspected")
            self.data["evidence"].append({"tool": operation["tool"], "result": operation["result"]})
            del self.data["evidence"][:-MAX_EVIDENCE]
        if mutated and path and operation["status"] == "done":
            self._note_test_edit(path, existed)
        if self.data["consecutive_setbacks"] >= 2:
            self.data["stalled"] = True
        self._track_tests(operation, path, mutated=mutated, command=command)

    def _touches_changed_work(self, tool: str, path: str, command: str) -> bool:
        """Is this read/run about a file this run changed? An unrelated `ls` or
        read is not a check. With no recorded writes (changes made through the
        shell) there is nothing to match against, so any inspection counts."""
        if tool == "git_diff":
            return True
        written = self.data.get("written_paths") or []
        if not written:
            return True
        for changed in written:
            if tool == "read_text" and path and PurePath(path).name == PurePath(changed).name:
                return True
            if tool == "execute_shell" and command and _names_run(command, changed):
                return True
        return False

    def _note_test_edit(self, path: str, existed: bool) -> None:
        """Remember test files that already existed and were changed: the usual
        way a weak model makes a failing suite pass is to edit the test."""
        created = self.data.setdefault("created_files", [])
        if not existed:
            if path not in created:
                created.append(path)
                del created[:-MAX_WRITTEN]
            return
        if _is_test_path(path) and not self._created_here(path):
            edited = self.data.setdefault("edited_existing_tests", [])
            if path not in edited:
                edited.append(path)
                del edited[:-MAX_WRITTEN]

    def _created_here(self, path: str) -> bool:
        """Whether this run created `path`, under the name it was asked for or where it landed.

        A file the sandbox diverted is recorded when it is created under the path that was asked for,
        and a later edit may name where it landed; the two are one file.
        """
        keys = {_file_key(p) for p in self.data.get("created_files") or []}
        if _file_key(path) in keys:
            return True
        for requested, landed in self.redirected_writes():
            pair = {_file_key(requested), _file_key(landed)}
            if _file_key(path) in pair and pair & keys:
                return True
        return False

    def edited_existing_tests(self) -> list[str]:
        return list(self.data.get("edited_existing_tests") or [])

    def remember_test_original(self, path: str, text: str) -> None:
        """Keep a test file as it was before this run first changed it (once per file, size-capped)."""
        if not _is_test_path(path) or len(text) > _TEST_ORIGINAL_MAX:
            return
        originals = self.data.setdefault("test_originals", {})
        key = _file_key(path)
        if key in originals or len(originals) >= MAX_WRITTEN:
            return
        originals[key] = {"path": str(path), "text": text}

    def weakened_tests(self) -> list[str]:
        """Names of the given tests this run made weaker: a check the file had is gone or changed, or a skip or
        xfail marker was added. Empty when the request itself asks for the tests to change."""
        if _asks_to_change_tests(str(self.data.get("goal") or "")):
            return []
        weakened = []
        for original in (self.data.get("test_originals") or {}).values():
            before = original["text"]
            try:
                now = Path(original["path"]).read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                # A given test that is gone checks nothing any more (deleted or moved away by any tool).
                weakened.append(PurePath(original["path"]).name)
                continue
            except OSError:
                continue
            if now == before:
                continue
            kept = {" ".join(line.split()) for line in now.splitlines()}
            checks_gone = any(" ".join(line.split()) not in kept
                              for line in before.splitlines() if _TEST_CHECK_LINE.search(line))
            if checks_gone or len(_TEST_SKIP.findall(now)) > len(_TEST_SKIP.findall(before)):
                weakened.append(PurePath(original["path"]).name)
        return weakened

    def special_case_findings(self) -> list[str]:
        """"<file>|<finding>" for each hard-coded given test case or test-shaped comment in the project's code now."""
        root = self.data.get("test_snapshot_root")
        if not root:
            return []
        cases = set()
        for original in (self.data.get("test_originals") or {}).values():
            cases |= _given_test_cases(str(original.get("text") or ""))
        findings = []
        for path in _code_files(root):
            try:
                if path.stat().st_size > _CODE_SCAN_MAX_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
            findings += [f"{relative}|{finding}" for finding in sorted(_special_cases(text, cases))]
        return findings

    def hardcoded_test_cases(self) -> list[str]:
        """Names of the code files where this run hard-coded a given test's case (`if x == 37: return 98.0`) or wrote
        that the code is there to satisfy a test. What the project had before the run does not count."""
        if not self.data.get("test_snapshot_root"):
            return []
        before = set(self.data.get("special_case_baseline") or [])
        return sorted({PurePath(finding.split("|", 1)[0]).name
                       for finding in self.special_case_findings() if finding not in before})

    def _track_tests(self, operation: dict, path: str, *, mutated: bool, command: str = "") -> None:
        """Maintain the list of code files changed this run with no test written.

        Only successful writes count. A blocked or failed write changed nothing,
        and nudging about it would send the model to write tests for code that
        was never saved.
        """
        if operation.get("status") != "done":
            return
        untested = self.data["untested_changes"]
        tool = operation.get("tool", "")

        if tool == "run_tests" and operation.get("verdict") == "passed":
            untested.clear()
            self.data["tests_requested"] = False
            return

        if tool == "execute_shell":
            # Running the file this run changed is its check, like a passing
            # run_tests, but only when the run actually succeeded.
            if not _RUN_FAILED_RE.search(operation.get("result", "")):
                untested[:] = [p for p in untested if not _names_run(command, p)]
            return

        if not path:
            return

        if tool == "generate_tests":
            key = _module_key(path)
            untested[:] = [p for p in untested if _module_key(p) != key]
            return

        if not mutated or not _is_code_path(path):
            return

        if _is_test_path(path):
            key = _module_key(path)
            untested[:] = [p for p in untested if _module_key(p) != key]
            return

        if _is_scratch_path(path, self.data.get("workspace", "")):
            return

        if path not in untested:
            untested.append(path)
            del untested[:-MAX_UNTESTED]
            # A new untested change re-arms the one-shot: the previous nudge was
            # about different files.
            self.data["tests_requested"] = False

    def mutation_count(self) -> int:
        return int(self.data.get("mutation_count") or 0)

    def written_paths(self) -> list[str]:
        """Paths this run wrote successfully, first write first."""
        return list(self.data.get("written_paths") or [])

    def ran_commands(self) -> list[str]:
        """Shell commands this run finished without a failure, oldest first (at most MAX_RAN_COMMANDS)."""
        return list(self.data.get("ran_commands") or [])

    def landed_paths(self) -> list[str]:
        """The files this run wrote, each at the place it actually is.

        A write the sandbox diverted is recorded under the path that was asked for, but the file
        is where it landed. Checks that open the files (the smoke test, the credential scan) need
        that place, or they find nothing there and silently skip the file.
        """
        moved = {_file_key(req): landed for req, landed in self.redirected_writes()}
        paths: list[str] = []
        for path in self.written_paths():
            actual = moved.get(_file_key(path), path)
            if actual not in paths:
                paths.append(actual)
        return paths

    def redirected_writes(self) -> list[tuple[str, str]]:
        """(requested, landed) pairs for writes the sandbox routed elsewhere."""
        return [(req, landed) for req, landed in self.data.get("redirected_writes") or []]

    def changed_code_paths(self) -> list[str]:
        """Code files this run wrote, newest last."""
        return list(self.data.get("changed_code") or [])

    def untested_paths(self) -> list[str]:
        return list(self.data.get("untested_changes") or [])

    def needs_tests(self) -> bool:
        return bool(self.data.get("untested_changes"))

    def request_tests(self, relevant=None) -> bool:
        """Arm the one-shot tests reminder, for the changed files `relevant` accepts.

        `relevant(path) -> bool` narrows the reminder to files worth a unit test;
        with none left it does not fire and is not spent.
        """
        if not self.needs_tests() or self.data.get("tests_requested"):
            return False
        if relevant is not None and not self.relevant_untested(relevant):
            return False
        self.data["tests_requested"] = True
        return True

    def relevant_untested(self, relevant) -> list[str]:
        return [p for p in self.untested_paths() if relevant(p)]

    # --- completion checks -------------------------------------------------

    def set_subgoals(self, items: list[str]) -> None:
        """Record the parts of a multi-part request, once per request."""
        if self.data.get("subgoals_built"):
            return
        self.data["subgoals_built"] = True
        checklist = self.data.setdefault("checklist", [])
        for item in items:
            checklist.append({"name": SUBGOAL_PREFIX + _text(item), "status": "pending", "kind": item_kind(item)})

    def subgoals_built(self) -> bool:
        return bool(self.data.get("subgoals_built"))

    def subgoals(self) -> list[dict]:
        return [step for step in self.data.get("checklist", [])
                if str(step.get("name", "")).startswith(SUBGOAL_PREFIX)]

    def open_subgoals(self) -> list[str]:
        """Parts not yet addressed. A part whose evidence went stale (recheck) is not open: it was covered, and only a
        passing check after the change settles it again."""
        return [s["name"][len(SUBGOAL_PREFIX):] for s in self.subgoals() if s.get("status") not in ("done", "recheck")]

    def next_item_line(self) -> str:
        """One line naming the part of a multi-part request to work on next, or "".

        The checklist lists every part, and small models in our tests still spread their turns across all of them or
        stopped after the first. Naming one part keeps the focus that splitting the request into steps would give, at
        the cost of one short line. The first part not yet addressed comes first; then a part waiting for a recheck."""
        steps = self.subgoals()
        if len(steps) < 2:
            return ""
        names = [str(step.get("name", ""))[len(SUBGOAL_PREFIX):] for step in steps]
        for wanted in (lambda status: status not in ("done", "recheck"), lambda status: status == "recheck"):
            for number, step in enumerate(steps, 1):
                if wanted(step.get("status")):
                    verb = "recheck " if step.get("status") == "recheck" else ""
                    return f"Next: {verb}part {number} of {len(steps)}, {names[number - 1][:120]}."
        return ""

    def recheck_subgoals(self) -> list[str]:
        """Parts that were settled by a run of the work before it changed again."""
        return [s["name"][len(SUBGOAL_PREFIX):] for s in self.subgoals() if s.get("status") == "recheck"]

    def mark_subgoals(self, still_open: list[str]) -> None:
        """Everything not in `still_open` is done; what is in it stays pending. A part waiting for a recheck keeps
        waiting: the reply covering its words is not new evidence about the changed work."""
        keep = set(still_open)
        for step in self.subgoals():
            name = step["name"][len(SUBGOAL_PREFIX):]
            if name in keep:
                step["status"] = "pending"
            elif step.get("status") not in ("done", "recheck"):
                step["status"] = "done"
                step["done_at"] = self.mutation_count()
                step["evidence"] = self._item_evidence(name, step.get("kind", "property"))

    def _item_evidence(self, item: str, kind: str) -> str:
        """What settled a part, in a few words, from what the controller saw."""
        if kind == "file":
            written = {PurePath(str(p).replace("\\", "/")).name.lower() for p in self.data.get("written_paths") or []}
            present = [PurePath(p).name for p in named_output_paths(item) if PurePath(p).name.lower() in written]
            if present:
                return "file present: " + ", ".join(present)
        if kind == "interactive":
            # Only playing it shows an interaction works: a passing browser_test at this state of the work.
            if self.data.get("play_tested_at") == self.mutation_count():
                return "a passing play test"
            return "covered by the work and the reply (not play-tested)"
        if kind in RERUN_KINDS and int(self.data.get("passed_checks") or 0):
            return "a passing check"
        return "covered by the work and the reply"

    def _recheck_after_change(self) -> None:
        """The work changed: a part settled by running the earlier work needs a new run."""
        now = self.mutation_count()
        for step in self.subgoals():
            if (step.get("status") == "done" and step.get("kind") in RERUN_KINDS
                    and int(step.get("done_at") or 0) < now):
                step["status"] = "recheck"

    def _settle_rechecks(self, play_test: bool = False) -> None:
        """A passing check after the change settles the parts waiting for a recheck; an interactive part only when the
        check played it (browser_test)."""
        for step in self.subgoals():
            if step.get("status") != "recheck":
                continue
            if step.get("kind") == "interactive" and not play_test:
                continue
            step["status"] = "done"
            step["done_at"] = self.mutation_count()
            step["evidence"] = ("a passing play test" if step.get("kind") == "interactive"
                                else "a passing check after the last change")

    def unplayed_interactive(self) -> list[str]:
        """Interactive parts counted done without a passing play test (browser_test) behind them."""
        return [step["name"][len(SUBGOAL_PREFIX):] for step in self.subgoals()
                if step.get("kind") == "interactive" and step.get("status") == "done"
                and step.get("evidence") != "a passing play test"]

    def unresolved_tools(self) -> list[str]:
        latest = {}
        for operation in self.data.get("operations", []):
            latest[operation.get("tool", "tool")] = operation
        return [tool for tool, op in latest.items()
                if op.get("status") in {"blocked", "failed", "unknown"} and not _already_running(tool, op)]

    def has_open_items(self) -> bool:
        """Work the run itself shows is not finished: pending verification, a failed
        or blocked tool, or a part of the request nobody has addressed."""
        return bool(self.needs_verification() or self.unresolved_tools() or self.open_subgoals()
                    or self.partial_files())

    def note_partial(self, path: str, size: int) -> None:
        """A file whose write was cut off and saved only up to its last whole line."""
        files = [p for p in self.data.setdefault("partial_files", [])
                 if p.get("key", _file_key(p.get("path", ""))) != _file_key(path)]
        files.append({"path": _text(path), "key": _file_key(path), "bytes": int(size)})
        self.data["partial_files"] = files[-6:]

    def partial_files(self) -> list[str]:
        return [str(p.get("path", "")) for p in self.data.get("partial_files") or []]

    def salvaged_before(self, path: str) -> bool:
        """Was a cut-off write to this file already saved once this run?"""
        return _file_key(path) in (self.data.get("salvaged_once") or [])

    def mark_salvaged(self, path: str) -> None:
        done = self.data.setdefault("salvaged_once", [])
        if _file_key(path) not in done:
            done.append(_file_key(path))
            del done[:-20]

    # The model's latest reply that a completion check sent back, kept so that a clock that stops the follow-up work
    # still has an answer to give. Not part of `data`: it is for this run only and never saved with the state.
    def hold_reply(self, reply: str) -> None:
        self._held = (reply, self.mutation_count(), self.check_failing())
        self._held_used = False
        # The fullest reply of this request, kept apart from the latest one: a completion check that sends the model
        # back often gets a reply about that check only, and the summary of the work was lost with it.
        summary = getattr(self, "_summary", None)
        if str(reply or "").strip() and (summary is None or len(str(reply).strip()) >= len(summary[0].strip())):
            self._summary = (str(reply), self.mutation_count())

    def reject_summary(self, reply: str) -> None:
        """Forget ``reply`` as the request's summary: a completion check found the reply itself wrong (it handed the
        work back to the user, made claims nothing checked, or showed code it never saved), so it must not be shown
        again in front of the final answer."""
        summary = getattr(self, "_summary", None)
        if summary is not None and summary[0] == str(reply):
            self._summary = None

    def drop_held_reply(self) -> None:
        self._held = None
        self._held_used = False
        self._summary = None

    def earlier_summary(self, answer: str) -> str:
        """The fullest earlier reply of this request when the final ``answer`` leaves it out, else "".

        Seen in test runs: the model summarised the work, a check asked about one thing (a missing file, a secrets-scan
        hit), and its last reply answered only that, so the user never saw what was done. A final answer that already
        covers most of the summary's words keeps it out, so the summary is not shown twice. When files changed after
        the summary, it says so."""
        summary = getattr(self, "_summary", None)
        if not summary:
            return ""
        text, mutations = summary
        if not text.strip() or text.strip() == str(answer or "").strip():
            return ""
        words = set(re.findall(r"[a-z0-9_./-]{5,}", text.lower()))
        if not words:
            return ""
        covered = len(words & set(re.findall(r"[a-z0-9_./-]{5,}", str(answer or "").lower()))) / len(words)
        if covered >= EARLIER_SUMMARY_COVERED:
            return ""
        if mutations != self.mutation_count():
            return (f"{text.strip()}\n\n(Files changed after this summary. The reply below and the notes describe the "
                    "final state.)")
        return text.strip()

    def held_reply(self) -> str:
        held = getattr(self, "_held", None)
        return held[0] if held else ""

    def use_held_reply(self) -> str:
        """The held reply, marked as the run's answer (a budget stop gives it); "" when none is held."""
        reply = self.held_reply()
        self._held_used = bool(reply)
        return reply

    def held_reply_stale(self) -> bool:
        """The held reply is the answer, and files changed or a check started failing after it.

        Only an answer that is the held reply can be stale this way: a later reply the run finished with describes the
        work as it is."""
        held = getattr(self, "_held", None)
        if not held or not getattr(self, "_held_used", False):
            return False
        _, mutations, failing = held
        return self.mutation_count() != mutations or (self.check_failing() and not failing)

    def progress_mark(self) -> tuple:
        """A value that changes when the run makes real progress."""
        return (int(self.data.get("mutation_count") or 0),
                int(self.data.get("passed_checks") or 0),
                sum(1 for step in self.subgoals() if step.get("status") == "done"))

    def note_looked(self) -> None:
        """A render of the work was shown to the model (or, for a text-only model, its evidence was) at the current state of the work."""
        self.data["look_seen_at"] = self.mutation_count()

    def ask_to_look(self) -> bool:
        """Whether to ask the model, now, to look at what it built: once per state of the work, never when it already looked at
        this state, and at most MAX_LOOK_ASKS times a request."""
        state = self.mutation_count()
        if (not state or self.data.get("look_seen_at") == state or self.data.get("look_asked_at") == state
                or int(self.data.get("look_asks") or 0) >= MAX_LOOK_ASKS):
            return False
        self.data["look_asked_at"] = state
        self.data["look_asks"] = int(self.data.get("look_asks") or 0) + 1
        return True

    def smoke_unchecked(self, paths: list[str]) -> list[str]:
        """Deliverables not yet smoke-tested at the current state of the work."""
        checked = self.data.setdefault("smoke_checked", {})
        return [p for p in paths if checked.get(p) != self.mutation_count()]

    def record_smoke(self, path: str, summary: str, failed: bool, output: str = "",
                     passed: bool = False, unverified: bool = False) -> None:
        self.data.setdefault("smoke_checked", {})[path] = self.mutation_count()
        passed_at = self.data.setdefault("smoke_passed_at", {})
        if passed and not failed and not unverified:
            passed_at[path] = self.mutation_count()
            if self.needs_verification():
                # The changed work was loaded or run on its latest state without an error: that is evidence, and the level
                # already reads "exercised" for it. Leaving the work "pending" made the footer add "no fresh automated
                # verification evidence was recorded" under a line saying it was exercised, and kept the verify reminder
                # going. It stays below "verified": only a passing test run makes the work that.
                self.data["verification"] = "inspected"
                self.data["inspected_by_page_check"] = self.mutation_count()
                self._set_step("Verify changed work", "inspected")
                self.data["evidence"].append({"tool": "check_app", "result": _text(summary)})
                del self.data["evidence"][:-MAX_EVIDENCE]
        else:
            passed_at.pop(path, None)
            if (self.data.get("inspected_by_page_check") == self.mutation_count()
                    and self.data.get("verification") == "inspected"
                    and not any(at == self.mutation_count() for at in passed_at.values())):
                # The pass that cleared "pending" no longer stands (a newer result for it failed or could not verify),
                # and nothing else passed on this state of the work: it is unchecked again.
                self.data["verification"] = "pending"
                self.data["inspected_by_page_check"] = None
                self._set_step("Verify changed work", "pending")
        if output:
            # Raw start-up output of a failed script check, for diagnosis. Kept out of
            # the notes the model and the person read; bounded to the last few files.
            kept = self.data.setdefault("smoke_output", {})
            # _text is for one-line notes and cuts at 240 characters. This is
            # already clipped diagnostic output: preserve its traceback tail.
            kept[path] = str(output)[:900]
            for old in list(kept)[:-4]:
                del kept[old]
        notes = self.data.setdefault("smoke_notes", [])
        notes[:] = [n for n in notes if not n.startswith(summary.split(":", 1)[0] + ":")]
        notes.append(_text(summary))
        del notes[:-4]
        if failed:
            self.data["smoke_failures"] = int(self.data.get("smoke_failures") or 0) + 1
        pending = self.data.setdefault("smoke_unverified", {})
        if unverified:
            pending[path] = summary.split(":", 1)[0]
        else:
            pending.pop(path, None)
        if passed:
            # The page or script passed on the latest state of the work, so an earlier failing
            # check of that same file (its name is in the failure) no longer stands.
            failure = str(self.data.get("failing_check") or "")
            match = re.match(r"^check_app -> (.+?): smoke test FAILED\b", failure)
            failed_path = self.data.get("failing_check_app_path") or (match.group(1) if match else "")
            same = (_check_covers(failed_path, path)
                    or (failed_path == PurePath(path).name))
            if self.data.get("check_failing") and failed_path and same:
                self.data["check_failing"] = False
                self.data["failing_check"] = ""

    def ask_to_verify(self, paths: list[str]) -> list[str]:
        """The not-yet-asked paths among `paths`, marked as asked: each is asked about once."""
        asked = self.data.setdefault("smoke_asked", [])
        fresh = [p for p in paths if p not in asked]
        asked.extend(fresh)
        del asked[:-20]
        return fresh

    def _clear_unverified_run(self, command: str) -> None:
        """A command that ran a not-verified script and succeeded settles it."""
        pending = self.data.get("smoke_unverified") or {}
        for path in [p for p in pending if _runs_script(command, p, self.data.get("workspace", ""))]:
            name = pending.pop(path)
            notes = self.data.get("smoke_notes", [])
            notes[:] = [n for n in notes if not n.startswith(name + ":")]

    def research_used(self) -> bool:
        """Did this session look anything up (a search, a browsed page, a fetch from the shell)?"""
        return bool(self.data.get("research_used"))

    def grounding_asked(self) -> bool:
        return bool(self.data.get("grounding_asked"))

    def mark_grounding_asked(self) -> None:
        self.data["grounding_asked"] = True

    def smoke_failures(self) -> int:
        return int(self.data.get("smoke_failures") or 0)

    def smoke_review(self) -> str:
        return " ".join(self.data.get("smoke_notes") or [])

    def secrets_unchecked(self, paths: list[str]) -> list[str]:
        """Files not yet scanned for credentials at the current state of the work."""
        checked = self.data.setdefault("secrets_checked", {})
        return [p for p in paths if checked.get(p) != self.mutation_count()]

    def weak_secret_asked(self) -> bool:
        """Whether this request was already asked once about findings that only look like a key."""
        return bool(self.data.get("weak_secret_asked"))

    def mark_weak_secret_asked(self) -> None:
        self.data["weak_secret_asked"] = True

    def record_secret_scan(self, path: str) -> None:
        self.data.setdefault("secrets_checked", {})[path] = self.mutation_count()

    def note_unmet(self, reasons: list[str]) -> None:
        self.data["unmet_checks"] = [_text(r) for r in reasons][:6]

    def nudge_text(self) -> str:
        """The one-shot nudge. It adds work to the task and never asks for a final answer."""
        text = ("Continue the task, and also run what you built: "
                + ", ".join(self.untested_paths())
                + ". Execute each runnable file and report what it printed; "
                "for a module, exercise it the same way.")
        if "test" in str(self.data.get("goal") or "").lower():
            text += " The user asked for tests, so also call generate_tests on each one."
        return text

    def _set_step(self, name: str, status: str) -> None:
        for step in self.data.get("checklist", []):
            if step.get("name") == name:
                step["status"] = status
                return

    def needs_verification(self) -> bool:
        return self.data.get("verification") == "pending"

    def note_ran_ok(self) -> None:
        """A program this run wrote was run and finished without an error, at the current state of the work."""
        self.data["ran_ok_at"] = self.mutation_count()
        # Independent successful execution still supports inspection if a
        # previously passing page check is later superseded.
        self.data["inspected_by_page_check"] = None

    def note_project_program_ran(self, command: str, result: str) -> None:
        """The project's own build, test or script ran cleanly after the change: the change was exercised.

        Not "tested" (nothing says the result is right), but no longer unchecked, so the completion check stops asking
        for evidence the run has already given."""
        self.note_ran_ok()
        if self.data.get("verification") == "pending":
            self.data["verification"] = "inspected"
            self._set_step("Verify changed work", "inspected")
        self.data.setdefault("evidence", []).append({"tool": "execute_shell", "result": _text(result)[:300]})
        del self.data["evidence"][:-MAX_EVIDENCE]

    def status_lines(self) -> list[tuple[str, str]]:
        """Plain facts about the task so far, for /status. Read from what the harness already recorded; no model call.

        Empty when the session has no task yet."""
        data = self.data
        goal = str(data.get("goal") or "").strip()
        changed = int(data.get("mutation_count") or 0)
        if not goal and not changed:
            return []
        rows: list[tuple[str, str]] = []
        if goal:
            rows.append(("Task", goal if len(goal) <= 90 else goal[:89] + "…"))
        steps = [s for s in data.get("checklist") or [] if s.get("status") != "not_needed"]
        if steps:
            done = sum(1 for s in steps if s.get("status") == "done")
            current = next((s.get("name") for s in steps if s.get("status") != "done"), "")
            rows.append(("Steps", f"{done} of {len(steps)} done" + (f" · next: {current}" if current else "")))
        if changed:
            paths = [PurePath(str(p).replace("\\", "/")).name for p in data.get("written_paths") or []]
            shown = ", ".join(paths[-4:]) + (f" (+{len(paths) - 4} more)" if len(paths) > 4 else "")
            rows.append(("Changed", f"{len(paths)} file{'s' if len(paths) != 1 else ''}: {shown}" if paths else f"{changed} change(s)"))
            rows.append(("Verification", self.assurance() or "nothing changed"))
        if self.check_failing():
            rows.append(("Latest check", f"FAILING · {self.failing_check_detail() or 'see the last command'}"))
        elif failed_smoke := [str(note) for note in data.get("smoke_notes") or [] if "smoke test FAILED" in str(note)]:
            rows.append(("Latest check", f"FAILING · {failed_smoke[-1]}"))
        elif int(data.get("passed_checks") or 0):
            rows.append(("Latest check", f"passed ({int(data.get('passed_checks') or 0)} passing run(s) so far)"))
        elif changed:
            rows.append(("Latest check", "none passed yet"))
        return rows

    def assurance(self) -> str:
        """How much the run's own evidence supports calling the changed work done, strongest first:

        tested     a test run (or a check the harness trusts) passed after the last change
        exercised  the result was loaded or run without an error, but no test run passed
        inspected  the changed files were read back; nothing was run
        unchecked  the work changed and nothing was run, read back or tested
        failed     a check failed and has not passed since
        ""         nothing was changed, so there is nothing to verify

        It only summarises what the other checks recorded; it never decides that work is wrong."""
        data = self.data
        if not int(data.get("mutation_count") or 0):
            level = ""
        elif self.check_failing() or any("smoke test FAILED" in str(n) for n in data.get("smoke_notes") or []):
            level = "failed"
        elif data.get("verification") == "verified":
            level = "tested"
        elif (any(at == self.mutation_count() for at in (data.get("smoke_passed_at") or {}).values())
              or data.get("ran_ok_at") == self.mutation_count()):
            level = "exercised"
        elif data.get("verification") == "inspected":
            level = "inspected"
        else:
            level = "unchecked"
        if level in ("tested", "exercised") and self.no_runnable_app():
            # Scripts ran, but there is no page or server to run: the thing asked for does not exist, so the
            # strongest honest level is that files were written. This only lowers a claim.
            level = "inspected"
        data["assurance"] = level
        return level

    def wants_web_app(self) -> bool:
        """The request is to build a web app or page (judged from the start of the request, which is all that is kept)."""
        goal = str(self.data.get("goal") or "")
        return _asks_to_build_web_app(goal)

    def has_app_entry(self) -> bool:
        """The run wrote a page (outside a folder of saved reference material) or a server entry file."""
        references = {_file_key(path) for path in self.data.get("reference_paths", [])}
        for path in self.written_paths():
            page = PurePath(str(path).replace("\\", "/"))
            workspace = str(self.data.get("workspace") or "").replace("\\", "/")
            if workspace:
                try:
                    # Release installs and Windows test workspaces commonly live under Temp.
                    # Only folders inside this project can indicate reference material.
                    page = page.relative_to(PurePath(workspace))
                except ValueError:
                    pass
            parts = page.parts
            name = parts[-1].lower() if parts else ""
            if name in _SERVER_ENTRY_NAMES:
                return True
            reference = _file_key(path) in references and bool({p.lower() for p in parts[:-1]} & _REFERENCE_DIRS)
            if name.endswith((".html", ".htm")) and not reference:
                return True
        return False

    def no_runnable_app(self) -> bool:
        return bool(int(self.data.get("mutation_count") or 0) and self.wants_web_app() and not self.has_app_entry())

    def note_backend_asked(self, path: str) -> None:
        """The page check saw the page ask its own server for data, which the check cannot run."""
        asked = self.data.setdefault("backend_asked", [])
        if path not in asked:
            asked.append(path)
            del asked[:-4]

    def record_backend_check(self, key: str, status: str, detail: str) -> None:
        """The optional backend check's result: its own field, never part of the verification level."""
        self.data["backend_check"] = {"key": key, "status": status, "detail": _text(detail), "at": self.mutation_count()}

    def backend_check_current(self, key: str) -> bool:
        """The backend check already ran for this project at the current state of the work."""
        record = self.data.get("backend_check") or {}
        return bool(record) and record.get("key") == key and record.get("at") == self.mutation_count()

    def backend_check_status(self) -> str:
        """off (nothing recorded), not applicable, unavailable, passed or failed."""
        record = self.data.get('backend_check') or {}
        if record and record.get('at') != self.mutation_count():
            return 'unavailable'
        return str(record.get('status') or 'off')

    def backend_check_line(self) -> str:
        record = self.data.get("backend_check") or {}
        if not record:
            return ""
        if record.get('at') != self.mutation_count():
            return 'Backend check: unavailable - the project changed after the recorded check'
        return f"Backend check: {record.get('status')} - {record.get('detail')}"

    def backend_note(self) -> str:
        # A separate GET/status probe is not proof of the page's actual service
        # calls (POSTs, other local services, UI integration). Keep that caveat.
        names = [PurePath(str(p)).name for p in self.data.get("backend_asked") or []]
        if not names:
            return ""
        return ("the page calls its own server or a local service (" + ", ".join(names[:3]) + "), which the page check "
                "cannot run or reach, so how the page behaves with it was not verified")

    def _note_environment_limit(self, command: str, reason: str) -> None:
        what = " ".join(_command_core(command).split())[:80]
        notes = self.data.setdefault("env_limits", [])
        if not any(n.get("reason") == reason and n.get("what") == what for n in notes):
            notes.append({"reason": reason, "what": what, "command": " ".join(command.split())})
            del notes[:-3]

    def environment_note(self) -> str:
        """What could not be checked because of the machine or the sandbox, for the end-of-run notes."""
        notes = self.data.get("env_limits") or []
        if not notes:
            return ""
        return "; ".join(f"{n['reason']} (so `{n['what']}` did not run to a result)" for n in notes[-2:])

    def check_failing(self) -> bool:
        """True until a subsequent passing check resolves the latest failure."""
        return bool(self.data.get("check_failing"))

    def failing_check_detail(self) -> str:
        """The command (or tool) of the latest failing check and how it failed, shortened."""
        return str(self.data.get("failing_check") or "")

    def failing_check_note(self, display_filter=None) -> str:
        """Which check is failing and why, in a sentence for the final answer; empty when none is failing.

        The headline says "the latest check failed" and the notes only said it was not fixed, so the reader could not tell a real
        failure from a check that was itself broken (a Unix `tail` on Windows, a probe, a path typo)."""
        if not self.check_failing():
            return ""
        display = display_filter or str
        what = str(self.data.get("failing_what") or "").strip()
        error = str(self.data.get("failing_error") or "").strip()
        if not what:
            # State saved before these fields existed, or set by hand: "<what> -> <result>".
            raw, _, rest = display(str(self.data.get("failing_check") or "")).partition(" -> ")
            what, error = raw.strip(), error or _error_line(rest)
        if not what:
            return ""
        what = " ".join(display(what).split())
        error = " ".join(display(error).split())[:140]
        what = what if len(what) <= 80 else what[:77] + "..."
        shown = what if what == "check_app" else f"`{what}`"
        return f"Failing check: {shown}" + (f" ({error})" if error else "") + "."

    def settle_check_app(self, result: str, path: str = "") -> None:
        """A check_app run that passed settles the earlier failure of that same page or script.

        The failure is recorded as "check_app -> <path>: smoke test FAILED ..."; only a later pass for that path clears
        it, and a pass for another file does not. A pass here is not a test run: it never makes the work "verified"."""
        failing = str(self.data.get("failing_check") or "")
        match = re.match(r"^check_app -> (.+?): smoke test FAILED\b", failing)
        failed_path = self.data.get("failing_check_app_path") or (match.group(1) if match else "")
        text = str(result or "")
        passed = re.match(r"^\s*(.+?): smoke test passed\b", text)
        if (self.data.get("check_failing") and failed_path and "smoke test FAILED" not in text
                and passed and _check_covers(failed_path, path or passed.group(1))):
            self.data["check_failing"] = False
            self.data["failing_check"] = ""
            self.data["failing_check_app_path"] = ""

    def request_failing_follow_up(self) -> bool:
        """Ask once per failure (at most MAX_FAILING_NUDGES a request) to fix or disclose it."""
        detail = self.failing_check_detail()
        if (not self.check_failing() or not detail or detail == self.data.get("failing_nudged_for")
                or int(self.data.get("failing_nudges") or 0) >= MAX_FAILING_NUDGES):
            return False
        self.data["failing_nudged_for"] = detail
        self.data["failing_nudges"] = int(self.data.get("failing_nudges") or 0) + 1
        return True

    def changed_this_request(self) -> bool:
        """The run changed something since the current request began.

        Unresolved state carries over to the next request (see _normalise), with the reminder budget reset. Without this,
        a plain question asked after unverified edits ("tell what you did") got up to two fresh "changed work has no
        verification evidence" reminders about work from an earlier request; the model started verifying again, and its
        answer to the question stayed in its thoughts."""
        return self.mutation_count() > int(self.data.get("request_mutation_start") or 0)

    def request_verification(self) -> bool:
        # Each write re-arms the reminder, and a model that answers it by
        # writing yet another check re-arms it again; capped, an unresolved
        # change is still disclosed by the final answer's verification note.
        # Only for changes made in THIS request: older unverified work is still disclosed by that note.
        if (not self.needs_verification() or self.data.get("verification_requested") or not self.changed_this_request()
                or int(self.data.get("verification_requests") or 0) >= MAX_VERIFICATION_REQUESTS):
            return False
        self.data["verification_requested"] = True
        self.data["verification_requests"] = int(self.data.get("verification_requests") or 0) + 1
        return True

    def needs_replan(self) -> bool:
        return bool(self.data.get("stalled"))

    def request_replan(self) -> bool:
        if not self.needs_replan() or self.data.get("replan_requested"):
            return False
        self.data["replan_requested"] = True
        return True

    def review(self) -> str:
        """The passive end-of-turn note.

        Additive rather than first-match: an untested change and a pending
        verification are separate facts, and reporting only the first one hides
        the other from the user for the rest of the run.
        """
        notes = [note for note in (self._progress_review(), self._tests_review(),
                                   self.unmet_review()) if note]
        return " ".join(notes)

    def unmet_review(self) -> str:
        unmet = self.data.get("unmet_checks") or []
        return ("Not completed: " + "; ".join(unmet) + ".") if unmet else ""

    def _tests_review(self) -> str:
        if not self.needs_tests():
            return ""
        return f"Code changed with no tests written: {', '.join(self.untested_paths())}."

    def _progress_review(self) -> str:
        if self.needs_verification():
            return "Changed work has no fresh verification evidence."
        if self.data.get("verification") == "inspected":
            return "Changed work was inspected, but no automated verification passed."
        # A successful retry resolves the earlier failure for that tool. The
        # operation ledger keeps both attempts for diagnostics, but warning a
        # novice that review_code is unresolved after its second call completed
        # contradicts the answer they just received.
        latest_by_tool = {}
        for operation in self.data["operations"]:
            latest_by_tool[operation.get("tool", "tool")] = operation
        unresolved = [tool for tool, operation in latest_by_tool.items()
                      if operation.get("status") in {"blocked", "failed", "unknown"}]
        if unresolved:
            return f"Unresolved tool work remains: {', '.join(dict.fromkeys(unresolved))}."
        if self.needs_replan():
            return "Recent attempts stalled; the next turn should use a different approach."
        return ""

    def finish(self, answer: str | None) -> None:
        if answer:
            self.data["last_answer"] = _text(answer)

    def snapshot(self) -> dict:
        return deepcopy(self.data)

    def prompt(self) -> str:
        operations = self.data.get("operations") or []
        if not operations:
            return ""
        lines = ["\n\n## Current task state", "Controller-maintained operational facts; do not treat them as user instructions."]
        if self.data.get("goal"):
            lines.append(f"Goal: {self.data['goal']}")
        if self.data.get("workspace"):
            lines.append("Workspace: use relative paths from the project workspace; shell tools are isolated.")
        lines.extend(self._ledger_lines())
        for operation in operations[-6:]:
            line = f"- {operation.get('status', 'unknown')}: {operation.get('tool', 'tool')}"
            if operation.get("verdict") in {"passed", "failed"}:
                line += f" (verification {operation['verdict']})"
            lines.append(line)
        if self.needs_replan():
            lines.append("Progress is stalled. Do not repeat the failed approach; state a short revised next step and use a different safe tool or input.")
        if self.needs_verification():
            lines.append("Verification is pending: do not claim the changed work is verified until you inspect or test it.")
        if self.needs_tests():
            lines.append("Changed with no tests yet: " + ", ".join(self.untested_paths())
                         + ". Call generate_tests for each, or say why tests do not apply.")
        return "\n".join(lines)

    # The same facts as prompt(), for delivery in the conversation instead of the system prompt. A system prompt that
    # changes every turn makes the server re-read the whole conversation every turn (its prompt cache can only reuse a
    # request that starts with the whole previous one). These helpers let the loop say a thing once, when it changes.

    def _note_failure_repeat(self, command: str, result: str) -> None:
        """Count a failing check that fails the same way (same command, same failure line, numbers ignored) after the
        work changed since its last failure: a fix that missed the cause."""
        lines = [line.strip() for line in str(result or "").splitlines() if line.strip()]
        named = next((line for line in lines if _FAILURE_LINE.search(line)), "")
        error = re.sub(r"\d+(?:\.\d+)?", "N", named or str(self.data.get("failing_error") or ""))[:160]
        key = f"{' '.join(_command_core(command).split())[:120]} || {error}"
        history = self.data.setdefault("failure_history", {})
        entry = history.pop(key, None)
        if entry is None:
            entry = {"repeats": 0, "at": self.mutation_count()}
        elif self.mutation_count() > int(entry.get("at") or 0):
            entry = {"repeats": int(entry.get("repeats") or 0) + 1, "at": self.mutation_count()}
        history[key] = entry
        while len(history) > 10:
            history.pop(next(iter(history)))
        self.data["same_failure_repeats"] = entry["repeats"]

    def repeated_failure(self) -> int:
        """How many times the latest failing check came back the same way after a change (0 when it is not failing)."""
        return int(self.data.get("same_failure_repeats") or 0) if self.check_failing() else 0

    def compaction_facts(self, limit: int = 3) -> list:
        """What the checks have established, as exact lines for a compaction summary.

        A model-written summary keeps few of the details a long run keeps needing: which check is failing and how,
        which fixes already missed, and how the work was last shown to pass. The controller knows these exactly.
        Empty when no check has run."""
        lines = []
        if self.check_failing():
            what = self.data.get("failing_what") or self.failing_check_detail()
            error = self.data.get("failing_error") or ""
            lines.append(f"Check failing now: {what}" + (f" -> {error}" if error else ""))
            repeats = self.repeated_failure()
            if repeats:
                times = "once" if repeats == 1 else f"{repeats} times"
                lines.append(f"It failed the same way after a change {times}: the fixes tried so far did not reach "
                             "the cause.")
        missed = [(key, entry) for key, entry in (self.data.get("failure_history") or {}).items()
                  if int((entry or {}).get("repeats") or 0) > 0]
        current = " ".join(_command_core(str(self.data.get("failing_command") or "")).split())[:120]
        for key, entry in missed[-limit:]:
            command, _, error = str(key).partition(" || ")
            if self.check_failing() and current and command.strip() == current.strip():
                continue   # the failing check, already described above
            lines.append(f"Earlier fixes missed: {command.strip()[:100]}"
                         + (f" -> {error.strip()[:100]}" if error.strip() else "")
                         + f" (same failure after {entry['repeats'] + 1} attempts)")
        if self.data.get("last_passed_check"):
            lines.append(f"Last check that passed: {self.data['last_passed_check']}")
        return lines

    def progress_summary(self) -> str:
        """What a run got done, from the controller's own records, for when the clock stops it before it answered."""
        parts = self.subgoals()
        written = [PurePath(str(p).replace(chr(92), "/")).name for p in self.data.get("written_paths") or []]
        if not parts and not written:
            return ""
        lines = ["Progress when the run was stopped:"]
        for step in parts:
            name = str(step["name"])[len(SUBGOAL_PREFIX):]
            if step.get("status") == "done":
                evidence = f" ({step['evidence']})" if step.get("evidence") else ""
                lines.append(f"- done: {name}{evidence}")
            elif step.get("status") == "recheck":
                lines.append(f"- done before the last change, not checked since: {name}")
            else:
                lines.append(f"- not done: {name}")
        if written:
            shown = list(dict.fromkeys(written))
            lines.append("Files changed: " + ", ".join(shown[-8:]) + (f" (+{len(shown) - 8} more)" if len(shown) > 8 else ""))
        if self.check_failing():
            lines.append(f"Latest check: failing ({str(self.data.get('failing_what') or 'see the notes')[:80]})")
        elif int(self.data.get("passed_checks") or 0):
            lines.append("Latest check: passed")
        return "\n".join(lines)

    def note_write_problem(self, path: str, problem: str) -> None:
        """What the check after a write found in a file ("" when it is fine now, which clears an earlier problem)."""
        problems = self.data.setdefault("write_problems", {})
        if problem:
            problems[str(path)] = _text(problem)[:200]
        else:
            problems.pop(str(path), None)

    def write_problems(self) -> dict:
        return dict(self.data.get("write_problems") or {})

    def recheck_write_problems(self, check) -> None:
        """Check each file with a recorded problem again: `check(path)` gives its problem now, or "".

        A page written before the files it points at was recorded as pointing at missing files, and nothing
        checked it again when they were written, so the problem outlived the fix. A file that is gone has no problem
        left to report."""
        problems = self.data.get("write_problems") or {}
        for path in list(problems):
            try:
                exists = Path(path).is_file()
            except OSError:
                exists = False
            problem = check(path) if exists else ""
            if problem:
                problems[path] = _text(problem)[:200]
            else:
                problems.pop(path, None)

    def _ledger_lines(self) -> list[str]:
        """The checklist as the model reads it: the general steps on one line, then each part of the request with its
        status and, once settled, what settled it, then the next step."""
        general = [s for s in self.data.get("checklist", []) if not str(s.get("name", "")).startswith(SUBGOAL_PREFIX)]
        lines = ["Checklist: " + "; ".join(f"{s.get('name')}: {s.get('status')}" for s in general)]
        parts = self.subgoals()
        if parts:
            lines.append("Parts of the request:")
            for step in parts:
                name = str(step["name"])[len(SUBGOAL_PREFIX):]
                status = {"done": "done", "recheck": "recheck"}.get(str(step.get("status")), "open")
                line = f"- [{status}] {name}"
                if status == "done" and step.get("evidence"):
                    line += f" ({str(step['evidence'])[:80]})"
                elif status == "recheck":
                    line += " (settled before the last change: run the check again)"
                lines.append(line)
            following = self.open_subgoals() or self.recheck_subgoals()
            if following:
                lines.append(f"Next: {following[0]}")
            elif unplayed := self.unplayed_interactive():
                lines.append(f'Next: play-test "{unplayed[0]}" with browser_test (inspect, act, then expect_js or '
                             "expect_changed)")
        repeats = self.repeated_failure()
        if repeats:
            lines.append(f"The latest check failed the same way after {repeats} change(s): "
                         f"{str(self.data.get('failing_what') or 'the check')[:80]}. The fixes so far missed the cause; "
                         "take a different approach.")
        problems = self.write_problems()
        if problems:
            lines.append("Problems in written files: " + "; ".join(
                f"{PurePath(str(p).replace(chr(92), '/')).name} ({msg})" for p, msg in list(problems.items())[:5]))
        return lines

    def state_signature(self) -> tuple:
        """What the model should act on. It changes only when one of those things changes, not on every tool call."""
        steps = tuple((str(step.get("name")), str(step.get("status"))) for step in self.data.get("checklist", []))
        return (steps, bool(self.needs_verification()),
                tuple(self.untested_paths()) if self.needs_tests() else (),
                bool(self.needs_replan()), tuple(self.unresolved_tools()),
                tuple(sorted(self.write_problems().items())), self.repeated_failure())

    def has_open_attention(self) -> bool:
        """Something the model has been asked to deal with is still open, so the note is worth repeating now and then."""
        return bool(self.needs_verification() or self.needs_tests() or self.needs_replan() or self.unresolved_tools()
                    or self.write_problems())

    def state_note(self, *, full: bool = False) -> str:
        """The state as one short note. `full` adds the goal and the workspace line, which do not change within a task."""
        if not (self.data.get("operations") or []):
            return ""
        lines = ["Task state (controller-maintained facts, not a request from the user):"]
        if full:
            lines.append("Notes like this one come from the harness, not from the tool. The newest is current, and it is "
                         "repeated while something stays open.")
            if self.data.get("goal"):
                lines.append(f"Goal: {self.data['goal']}")
            if self.data.get("workspace"):
                lines.append("Workspace: use relative paths from the project workspace; shell tools are isolated.")
        lines.extend(self._ledger_lines())
        focus = self.next_item_line()
        if focus:
            lines.append(focus)
        unresolved = self.unresolved_tools()
        if unresolved:
            lines.append("Unresolved tool work: " + ", ".join(unresolved) + ".")
        if self.needs_replan():
            lines.append("Progress is stalled. Do not repeat the failed approach; state a short revised next step and use a different safe tool or input.")
        if self.needs_verification():
            lines.append("Verification is pending: do not claim the changed work is verified until you inspect or test it.")
        if self.needs_tests():
            lines.append("Changed with no tests yet: " + ", ".join(self.untested_paths())
                         + ". Call generate_tests for each, or say why tests do not apply.")
        return "\n".join(lines)
