"""Does the thing the run built actually work? A deterministic smoke test.

A web page is loaded in headless Chromium (Playwright) from a throwaway static
server bound to 127.0.0.1 that serves only the page's own folder. Requests to any
other host are intercepted and aborted, so untrusted page code cannot reach the
network, and nothing here loosens the SSRF rules or the browse_page gating. The
page fails the check on a page error, a console error from its own code, a
missing or failing own-origin asset, a first control that an overlay blocks, or a
first control whose click changes nothing. After that first click it keeps
clicking the next visible controls (a bounded number, a bounded time) and fails on
any page error those clicks raise, so a screen that only breaks on the third click
is found too. A request to an external host (hotlinked fonts, images, CDN scripts)
is only a warning.

A script must compile (Python) or parse (Node). When a read-only sandbox runner
is supplied it also gets a brief startup check there. A script whose source
actually listens for connections is a server: it is started in that sandbox and
must accept a connection on the port its own source declares; a server whose
port cannot be determined is reported as unverified, not guessed. Without
Chromium the page check reports "unavailable" instead of failing the task.
Dependency errors from blocked external scripts are inconclusive, never proof
that the page passed.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import re
import shlex
import time
import http.server
import os
import shutil
import subprocess
import threading
import uuid
from urllib.parse import unquote, urlsplit
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

WEB_SUFFIXES = frozenset({".html", ".htm"})
PYTHON_SUFFIXES = frozenset({".py"})
NODE_SUFFIXES = frozenset({".js", ".mjs", ".cjs"})
DEFAULT_TIMEOUT = 20.0
# How long a started server gets to open its port, and the sandbox clock for the
# whole probe (spawn overhead plus the wait). A refused port costs the full
# window; serving or crashing returns as soon as it happens.
BOOT_WAIT = 10.0
BOOT_RUN_TIMEOUT = 15


CLICK_THROUGH_STEPS = 12   # further controls clicked after the first; 0 = only the first
MAX_ITEMS = 5
MAX_REPORT_CHARS = 1800

PASS, FAIL, UNAVAILABLE, SKIPPED = "pass", "fail", "unavailable", "skipped"


@dataclass
class Report:
    kind: str                     # "web" or "script"
    target: str
    status: str                   # pass | fail | unavailable | skipped
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    console: list[str] = field(default_factory=list)
    note: str = ""
    output: str = ""              # what a script printed when started (clipped); for diagnosis only
    ask: bool = False             # not verified, and worth asking the model to run it itself

    @property
    def failed(self) -> bool:
        return self.status == FAIL

    def summary(self) -> str:
        name = Path(self.target).name or self.target
        if self.status == PASS:
            tail = f" ({len(self.warnings)} warning{'s' if len(self.warnings) != 1 else ''})" if self.warnings else ""
            # A page that calls a server or a local service this check cannot reach passed without that call being tried.
            # "(5 warnings)" hid it, so the count is named.
            calls = sum(1 for w in self.warnings if "asked the server for" in str(w) or "calls a local service" in str(w))
            if calls:
                tail = tail[:-1] + f"; {calls} call{'s' if calls != 1 else ''} to a service it could not reach, not verified)"
            # "compiles; not executed" is a pass only in status; say so, or the
            # summary reads as if the script had been run.
            ran = f" - {self.note}" if "not executed" in self.note else ""
            return f"{name}: smoke test passed{tail}{ran}"
        if self.status == FAIL:
            return f"{name}: smoke test FAILED - " + "; ".join(self.failures[:2])
        return f"{name}: smoke test {self.status}" + (f" ({self.note})" if self.note else "")

    def text(self, limit: int = MAX_REPORT_CHARS) -> str:
        """The report the model reads: what failed, what only warned, the console."""
        lines = [self.summary()]
        if self.status == FAIL:
            lines += [f"- {item}" for item in self.failures[:MAX_ITEMS]]
        if self.warnings:
            lines.append("Warnings (not failures):")
            lines += [f"- {item}" for item in self.warnings[:MAX_ITEMS]]
        if self.console and self.status != PASS:
            lines.append("Console:")
            lines += [f"  {item}" for item in self.console[:MAX_ITEMS]]
        if self.note and self.status in (PASS, FAIL):
            lines.append(self.note)
        return "\n".join(lines)[:limit]


# --- Chromium ------------------------------------------------------------------------------

# Set by the engine to its own lookup (agent8088's playwright-browsers folder
# first, then Playwright's default cache), so the page check launches the same
# Chromium browse_page does. Unset, only Playwright's default location is asked,
# which is not where the installer puts agent8088's browser.
locate_chromium: Callable[[], str | None] | None = None


def chromium_available() -> bool:
    """Whether Playwright's Chromium is installed."""
    return chromium_executable() is not None


def chromium_executable() -> str | None:
    """The Chromium the page check launches, or None when none was found or the
    probe did not finish in time.

    A miss is never remembered: a browser installed (or a lookup that timed out)
    mid-run is found by the next check instead of smoke tests staying off for the
    rest of the session. Hits are cheap, the engine's lookup memoizes them.
    Probed on its own thread: the sync API starts an event loop, which must not
    be the caller's."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return None
    found: list = []

    def probe():
        try:
            found.append(locate_chromium() if locate_chromium else _default_chromium())
        except Exception:  # noqa: BLE001 -- any launch problem means "not available"
            found.append(None)

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(30)
    path = found[0] if found else None
    return path if path and os.path.exists(path) else None


def _default_chromium() -> str | None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return p.chromium.executable_path


# Tokenize strings/comments as whole units: an example containing `from "../"`
# in prose, a comment, a regex or a string is not a browser resource reference.
_RESOURCE_TOKEN = re.compile(
    r"(?P<skip>\s+|//[^\r\n]*|/\*[\s\S]*?\*/)"
    r'''|(?P<string>"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`)'''
    r"|(?P<regex>/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\r\n\\\[])+/[a-z]*)"
    r"|(?P<word>[$\w]+)|(?P<punct>[^\s])")


def _resource_tokens(code: str, *, css=False):
    tokens, offset = [], 0
    while offset < len(code):
        match = _RESOURCE_TOKEN.match(code, offset)
        if not match:
            offset += 1
            continue
        kind, text = match.lastgroup, match.group()
        if css and kind == 'skip' and text.startswith('//'):
            kind, text = 'punct', '//'
        postfix = len(tokens) >= 2 and [t[1] for t in tokens[-2:]] in (['+', '+'], ['-', '-'])
        if kind == 'regex' and (css or postfix or (tokens and tokens[-1][1] not in (
                '=', '(', '[', '{', ',', ':', ';', '!', '?', '>', '|', '&', '+', '-', '*', '~', '^',
                'return', 'yield', 'case'))):
            kind, text = 'punct', '/'  # Division must not swallow a later import.
        offset = match.start() + len(text)
        if kind != 'skip':
            tokens.append((kind, text))
    return tokens


def _resource_string(token) -> str | None:
    kind, text = token
    if kind != "string" or (text.startswith('`') and '${' in text):
        return None
    def escape(match):
        value = match.group()[1:]
        if value.startswith(('u', 'x')):
            try:
                return chr(int(value[1:].strip('{}'), 16))
            except (ValueError, OverflowError):
                return ''
        return {'n': '\n', 'r': '\r', 't': '\t', '\n': '', '\r\n': ''}.get(value, value)
    return re.sub(r"\\(?:u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])",
                  escape, text[1:-1])


def _code_resources(code: str, *, css=False):
    tokens = _resource_tokens(code, css=css)
    values = [text for _, text in tokens]
    closing, stack = {}, []
    if css:
        for k, value in enumerate(values):
            if value == '(':
                stack.append(k)
            elif value == ')' and stack:
                closing[stack.pop()] = k
    for i, (kind, text) in enumerate(tokens):
        if kind != 'word':
            continue
        if css:
            if text.lower() != 'url' or values[i + 1:i + 2] != ['(']:
                continue
            j = i + 2
            end = closing.get(i + 1)
            if end is None:
                continue
            if j < len(tokens) and tokens[j][0] == 'string':
                yield _resource_string(tokens[j]) or ''
            else:
                yield ''.join(values[j:end])
            continue
        if i and values[i - 1] == '.':
            continue  # Arbitrary object methods are not known browser APIs.
        if text == 'from' and i + 1 < len(tokens):
            yield _resource_string(tokens[i + 1]) or ''
        elif text == 'import' and i + 1 < len(tokens) and tokens[i + 1][0] == 'string':
            yield _resource_string(tokens[i + 1]) or ''
        elif text in ('import', 'fetch', 'importScripts', 'URL') and values[i + 1:i + 2] == ['(']:
            j = i + 2
            if text == 'URL' and (not i or values[i - 1] != 'new'
                    or values[j + 1:j + 8] != [',', 'import', '.', 'meta', '.', 'url', ')']):
                continue  # An explicit unrelated base does not resolve against this page.
            while j < len(tokens):
                value = _resource_string(tokens[j])
                if value is None:
                    break
                if text != 'URL' and values[j + 1:j + 2] not in ([','], [')']):
                    break  # Computed arguments are not statically known paths.
                yield value
                if text != 'importScripts' or values[j + 1:j + 2] != [',']:
                    break
                j += 2


class _PageResources(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.references = []
        self.base_href = None
        self.inert = []
        self.inline = None
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag in ('template', 'noscript'):
            self.inert.append(tag)
            return
        if self.inert:
            return
        attrs = dict(attrs)
        if tag == 'base':
            if self.base_href is None and 'href' in attrs:
                self.base_href = attrs['href'] or ''
            return
        for name in ('src', 'href'):
            if attrs.get(name):
                self.references.append(attrs[name])
        if attrs.get('style'):
            self.references.extend(_code_resources(attrs['style'], css=True))
        script_type = str(attrs.get('type') or '').lower()
        if tag == 'style' or (tag == 'script' and not attrs.get('src') and script_type in
                ('', 'module', 'text/javascript', 'application/javascript')):
            self.inline, self.chunks = tag, []

    def handle_data(self, data):
        if self.inline:
            self.chunks.append(data)

    def handle_endtag(self, tag):
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
            return
        if tag == self.inline:
            self.references.extend(_code_resources(''.join(self.chunks), css=tag == 'style'))
            self.inline, self.chunks = None, []


def _reference_parent_depth(reference: str) -> int:
    try:
        url = urlsplit(reference.replace('\\', '/'))
    except ValueError:
        return 0
    if url.scheme or url.netloc or url.path.startswith('/'):
        return 0
    position, lowest = 0, 0
    for part in unquote(url.path).split('/'):
        if part == '..':
            position -= 1
        elif part not in ('', '.'):
            position += 1
        lowest = min(lowest, position)
    return -lowest


def serve_root(page: Path) -> Path:
    """The folder to serve: the page's own, or the ancestor its `../` links reach.

    A page in docs/ that loads ../style.css needs the folder above it, or every
    correct site with a shared stylesheet is reported broken. The same holds for a
    page in test/ whose module script imports "../js/game.js": served from test/,
    every import answered 404 and a working page was reported broken. Bounded to
    three levels and never above the filesystem root.
    """
    page = Path(page)
    try:
        text = page.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return page.parent
    resources = _PageResources()
    try:
        resources.feed(text)
        resources.close()
    except (ValueError, AssertionError):
        return page.parent
    references = resources.references
    if resources.base_href:
        try:
            base = urlsplit(resources.base_href)
        except ValueError:
            return page.parent
        if base.scheme or base.netloc or base.path.startswith('/'):
            references = []  # These references cannot ascend relative to the page.
        else:
            directory = base.path.rsplit('/', 1)[0] + '/' if '/' in base.path else ''
            references = [directory + ref if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*:', ref)
                          and not ref.startswith(('/', '#'))
                          else ref for ref in references]
    depth = max((_reference_parent_depth(ref) for ref in references), default=0)
    root = page.parent
    for _ in range(min(depth, 3)):
        if root.parent == root:
            break
        root = root.parent
    return root


_BACKEND_FILES = frozenset({"server.js", "server.mjs", "server.cjs", "server.ts", "server.py", "app.py", "main.py",
                            "api.py", "manage.py", "server.rb", "server.go", "server.php"})
_BACKEND_PACKAGES = re.compile(r'"(?:express|fastify|koa|hono|@hapi/hapi|next|nuxt|socket\.io)"')
_BACKEND_REQUIREMENTS = re.compile(r"^\s*(?:flask|fastapi|django|aiohttp|starlette|tornado|bottle)\b", re.I | re.M)
_BACKEND_STATUSES = (404, 405, 501)
# Tag only errors produced by decoding an actual missing-backend response.
# Tag the rejected native decoder error with a per-check nonce; unrelated
# JSON.parse failures receive no tag. The observer strips it from diagnostics.
# Promise rejection and the SyntaxError type are preserved.
_BACKEND_JSON_ERRORS_JS = r"""marker => {
    const original = Response.prototype.json;
    Response.prototype.json = function (...args) {
        const parsed = original.apply(this, args);
        let unavailable = false;
        try {
            const url = new URL(this.url);
            const path = url.pathname;
            const route = path === '/api' || path.startsWith('/api/') || !path.split('/').pop().includes('.');
            unavailable = url.origin === location.origin && [404, 405, 501].includes(this.status) && route;
        } catch (_) {}
        if (!unavailable) return parsed;
        return parsed.catch(error => {
            if (error instanceof SyntaxError) error.message += ' [' + marker + ']';
            throw error;
        });
    };
}"""


_STATUS_CODE_MESSAGE = re.compile(
    r"^(?:error:\s*)?(?:http|status|request failed with status(?: code)?)\s*:?\s*(\d{3})\b[^\n]{0,20}$", re.IGNORECASE)


def _is_status_code_error(message: str, codes) -> bool:
    """A page error that is only the status code of a backend reply the check set aside (`HTTP 404`)."""
    found = _STATUS_CODE_MESSAGE.match(message.strip())
    return bool(found) and int(found.group(1)) in set(codes)


def _is_route(path: str) -> bool:
    """An address that is a route of a server (/api/status, /ai-move), not a file (/data.json)."""
    clean = path.split("?")[0].split("#")[0]
    return clean == "/api" or clean.startswith("/api/") or "." not in clean.rsplit("/", 1)[-1]


def has_backend(root: Path, page: Path | None = None) -> bool:
    """Whether the project around this page has a server of its own.

    Looked for in the folder served and up to three folders above it (the page may sit in `public/`):
    a conventional server file, a package.json that starts one or depends on a server framework, or
    Python requirements that name a web framework. Only used to tell a request the static check could
    not answer from a file that is genuinely missing, so a wrong "yes" costs a warning, not a verdict.
    """
    folder = Path(root)
    for _ in range(4):
        try:
            names = {entry.name for entry in folder.iterdir() if entry.is_file()}
        except OSError:
            names = set()
        if names & _BACKEND_FILES:
            return True
        try:
            if "package.json" in names:
                try:
                    package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
                except (ValueError, UnicodeError):
                    package = {}
                if isinstance(package, dict):
                    scripts = package.get("scripts", {})
                    if isinstance(scripts, dict) and isinstance(scripts.get("start"), str) and scripts["start"].strip():
                        return True
                    for section in ("dependencies", "devDependencies", "optionalDependencies"):
                        dependencies = package.get(section, {})
                        if isinstance(dependencies, dict) and any(
                                _BACKEND_PACKAGES.fullmatch(json.dumps(name)) for name in dependencies):
                            return True
            if "requirements.txt" in names and _BACKEND_REQUIREMENTS.search(
                    (folder / "requirements.txt").read_text(encoding="utf-8", errors="ignore")):
                return True
        except OSError:
            pass
        if folder.parent == folder:
            break
        folder = folder.parent
    return False


# --- the static server -------------------------------------------------------------------------

def _handler(root: Path, deny: Callable[[str], bool] | None):
    real_root = os.path.realpath(root)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, *args):  # silence
            pass

        def translate_path(self, path):
            translated = super().translate_path(path)
            real = os.path.realpath(translated)
            # Nothing outside the page's own folder, symlinks included, and
            # nothing the harness treats as a credential file.
            if real != real_root and not real.startswith(real_root + os.sep):
                return os.path.join(real_root, "__outside_root__")
            if deny is not None and deny(real):
                return os.path.join(real_root, "__denied__")
            return translated

        def list_directory(self, path):  # no folder listings, only files and index pages
            self.send_error(404)
            return None

        def do_POST(self):  # GET and HEAD only
            # Closing with an unread request body can discard the 405 response
            # as a TCP reset on Windows. Drain only a small, time-bounded body;
            # never execute the request or wait indefinitely for its sender.
            try:
                remaining = min(65536, max(0, int(self.headers.get("Content-Length", "0"))))
            except (ValueError, OverflowError):
                remaining = 0
            previous_timeout = self.connection.gettimeout()
            deadline = time.monotonic() + 0.2
            try:
                while remaining and time.monotonic() < deadline:
                    self.connection.settimeout(min(0.2, max(0.001, deadline - time.monotonic())))
                    chunk = self.rfile.read1(min(8192, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            finally:
                self.connection.settimeout(previous_timeout)
            self.send_error(405)

        do_PUT = do_DELETE = do_PATCH = do_POST

    return Handler


# --- the page check ------------------------------------------------------------------------------

# Whether a click on a control is expected to change the page. A filter, an undo, an export or an
# "Add" button next to an empty field can all do nothing by design, so a click that changes nothing
# says something about the page only when the control is one that must act. A control that is already the current
# tab is not one. An action button or a pressed toggle can still be expected to act.
_COMMITTAL_JS = """
  // Starting again ("New game", "Restart", "Play again") changes nothing on a page that has only just started.
  const NOOP_OK = /\\b(undo|redo|close|cancel|back|previous|prev|reset|clear|delete|remove|exit|quit|forfeit|export|import|download|upload|print|copy|share|save|mute|sound|audio|music|help|about|settings|menu|more|toggle|theme|restart|replay|rewind|refresh|reload|new\\s+game|start\\s+over|play\\s+again|try\\s+again)\\b/i;
  const emptyField = x => {
    const t = (x.getAttribute('type') || 'text').toLowerCase();
    if (['button', 'submit', 'checkbox', 'radio', 'hidden', 'file', 'reset', 'image'].includes(t)) return false;
    const r = x.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && !x.value;
  };
  const hasEmptyField = root => (root.matches && root.matches('input, textarea') && emptyField(root))
    || [...(root.querySelectorAll ? root.querySelectorAll('input, textarea') : [])].some(emptyField);
  const emptyFieldNear = el => {
    let p = el.parentElement;
    if (p === document.body) {   // a loose toolbar: only the neighbours count, not the whole page
      const kids = [...p.children], at = kids.indexOf(el);
      return kids.slice(Math.max(0, at - 3), at + 4).some(hasEmptyField);
    }
    for (let i = 0; i < 2 && p && p !== document.body; i++, p = p.parentElement) {
      if (hasEmptyField(p)) return true;
    }
    return false;
  };
  const labelOf = el => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
  // Selected navigation may be a no-op. Styling alone must not excuse a dead action button;
  // aria-pressed describes an on/off toggle, which should still react to a click.
  const isCurrent = el => {
    const role = (el.getAttribute('role') || '').toLowerCase();
    const classes = typeof el.className === 'string' ? el.className : '';
    const tab = role === 'tab' || /(^|\\s)tab($|[\\s_-])/i.test(classes);
    const current = el.getAttribute('aria-current');
    return el.getAttribute('aria-selected') === 'true'
      || (!!current && current !== 'false' && (tab || role === 'link' || el.tagName === 'A'))
      || (tab && /(^|\\s)(?:(?:is|tab)[_-])?(active|selected|current)($|\\s)/i.test(classes));
  };
  const committal = el => el.tagName !== 'SELECT' && el.getAttribute('aria-disabled') !== 'true'
    && !/disabled/i.test(typeof el.className === 'string' ? el.className : '')
    && !NOOP_OK.test(labelOf(el)) && !emptyFieldNear(el) && !isCurrent(el);
"""

_FIRST_CONTROL_JS = """() => {
  const selector = 'button, input[type=button], input[type=submit], [role=button], [onclick], summary, select, a[href^="#"]';
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && !el.disabled;
  };
  /*COMMITTAL*/
  const found = [...document.querySelectorAll(selector)].filter(visible);
  const el = found.find(committal) || found[0];
  if (!el) return null;
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  const top = document.elementFromPoint(x, y);
  const name = n => n ? n.tagName.toLowerCase() + (n.id ? '#' + n.id : '')
                        + (typeof n.className === 'string' && n.className.trim() ? '.' + n.className.trim().split(/\\s+/)[0] : '') : 'nothing';
  return {x, y, label: name(el), text: (el.innerText || el.value || '').trim().slice(0, 40),
          blocked: !(top && (top === el || el.contains(top))), blocker: name(top),
          committal: committal(el)};
}""".replace("/*COMMITTAL*/", _COMMITTAL_JS)

# The next visible, unblocked control not clicked yet. Outermost elements only (a card and
# every child that inherits its pointer cursor are one control), and controls that lead
# away from the work (back, quit, close, reset, delete) come last so a click-through
# gets deeper before it backs out.
_NEXT_CONTROL_JS = """(seen) => {
  const selector = 'button, input[type=button], input[type=submit], [role=button], [onclick], summary, a[href^="#"], [tabindex]:not([tabindex="-1"])';
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && !el.disabled;
  };
  /*COMMITTAL*/
  const candidates = [...document.querySelectorAll('body *')].slice(0, 3000)
    .filter(el => visible(el) && (el.matches(selector) || getComputedStyle(el).cursor === 'pointer'));
  const set = new Set(candidates);
  const outer = candidates.filter(el => { for (let p = el.parentElement; p; p = p.parentElement) if (set.has(p)) return false; return true; });
  const away = /\\b(back|quit|exit|forfeit|close|cancel|reset|clear|delete|remove all|new teams?)\\b/i;
  const info = el => {
    el.scrollIntoView({block: 'center', inline: 'center'});
    const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    const top = document.elementFromPoint(x, y);
    const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
    const name = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
      + (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/)[0] : '');
    return {x, y, text, label: name, sig: name + '|' + text + '|' + Math.round(x / 40) + ',' + Math.round(y / 40),
            blocked: !(top && (top === el || el.contains(top))), committal: committal(el)};
  };
  const fresh = outer.map(info).filter(i => !seen.includes(i.sig));
  const open = fresh.filter(i => !i.blocked);
  const first = open.find(i => !away.test(i.text)) || open[0];
  if (first) return first;
  return fresh.length ? {sig: fresh[0].sig, skipped: true} : null;
}""".replace("/*COMMITTAL*/", _COMMITTAL_JS)

# A dropdown is used by choosing another entry, not by clicking it: a click only opens the list and changes nothing the
# page can see. This picks the next entry of the select under the point and fires the events a person's choice would.
_CHANGE_SELECT_JS = """([x, y]) => {
  let el = document.elementFromPoint(x, y);
  while (el && el.tagName !== 'SELECT') el = el.parentElement;
  if (!el || el.options.length < 2) return false;
  el.selectedIndex = (el.selectedIndex + 1) % el.options.length;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""

_STATE_JS = """() => {
  const h = s => { let a = 0; for (let i = 0; i < s.length; i++) a = (a * 31 + s.charCodeAt(i)) | 0; return a; };
  const canvases = [...document.querySelectorAll('canvas')].map(c => { try { return h(c.toDataURL()); } catch (e) { return 'x'; } });
  const values = [...document.querySelectorAll('input,textarea,select')].map(i => i.value + ':' + i.checked);
  return JSON.stringify([h(document.documentElement.outerHTML), location.href, document.title, canvases, values]);
}"""

# toDataURL() reads a WebGL canvas back blank unless the page kept its drawing buffer, so the state above cannot tell
# whether a click changed a 3D scene. What a person sees is in a screenshot, so the visible canvases are compared by their
# pixels as well. Only the part inside the viewport is taken, and at most four canvases.
_CANVAS_RECTS_JS = """() => [...document.querySelectorAll('canvas')].map(c => {
  const r = c.getBoundingClientRect();
  const x = Math.max(0, r.left), y = Math.max(0, r.top);
  return {x: x, y: y, width: Math.min(innerWidth, r.right) - x, height: Math.min(innerHeight, r.bottom) - y};
}).filter(r => r.width >= 16 && r.height >= 16).slice(0, 4)"""


def _canvas_shots(tab) -> list[str] | None:
    """Fingerprints of what the visible canvases show, taken from a screenshot of each.

    Returns ``[]`` when the page has no visible canvas, and ``None`` when there is one that could not be captured, so the
    caller can call a click "not verified" instead of "changed nothing".
    """
    try:
        rects = tab.evaluate(_CANVAS_RECTS_JS)
        if not rects:
            return []
        return [hashlib.sha1(tab.screenshot(clip=rect)).hexdigest() for rect in rects]
    except Exception:  # noqa: BLE001 -- the page navigated, closed, or the capture failed
        return None


_EXTERNAL_SYMPTOM = re.compile(
    r"is not defined|Cannot read propert(?:y|ies) of undefined|is not a function|"
    r"Failed to load resource|\$ is not|jQuery", re.IGNORECASE)


def _click_through(tab, steps: int, budget: float, failures: list, seen: list,
                   effects: list | None = None) -> tuple[int, int, list[str]]:
    """Click up to ``steps`` further controls; returns (clicked, changed, idle).

    ``changed`` is how many clicks visibly did something (the page changed, or a dialog,
    download, file chooser or new tab opened, which ``effects`` records). ``idle`` names
    the controls that must act but did nothing, for the report to mention.

    Stops when the page leaves its own address, when no new control is visible, or when
    the time budget is spent. A page error raised by a click is annotated with the
    control that caused it. Whatever the clicks break is collected by the page's own
    error listeners, so this only drives the page.
    """
    effects = effects if effects is not None else []
    deadline = time.monotonic() + budget
    start = tab.url.split("#")[0]
    clicked = changed = 0
    idle: list[str] = []
    while clicked < steps and time.monotonic() < deadline:
        try:
            nxt = tab.evaluate(_NEXT_CONTROL_JS, seen)
        except Exception:  # noqa: BLE001 -- the page navigated or closed
            break
        if not nxt:
            break
        seen.append(nxt["sig"])
        if nxt.get("skipped"):
            continue   # covered by something else; not a control to click
        known, effects_before = len(failures), len(effects)
        try:
            before = tab.evaluate(_STATE_JS)
        except Exception:  # noqa: BLE001
            before = None
        shots_before = _canvas_shots(tab)
        try:
            tab.mouse.click(nxt["x"], nxt["y"])
            tab.wait_for_timeout(150)
        except Exception:  # noqa: BLE001
            break
        clicked += 1
        cause = f" (after clicking {nxt['label']}" + (f" \"{nxt['text']}\"" if nxt["text"] else "") + ")"
        for i in range(known, len(failures)):
            if failures[i].startswith(("page error", "console error")):
                failures[i] += cause
        try:
            did_something = tab.evaluate(_STATE_JS) != before or len(effects) > effects_before
        except Exception:  # noqa: BLE001 -- the click navigated away: that is a change
            did_something = True
        unsure = False
        if not did_something and shots_before != []:   # a canvas is on the page: compare what it shows
            shots_after = _canvas_shots(tab) if shots_before is not None else None
            if shots_before is None or shots_after is None:
                unsure = True
            else:
                did_something = shots_after != shots_before
        if did_something:
            changed += 1
        elif nxt.get("committal") and not unsure:
            idle.append(f"{nxt['label']}" + (f" \"{nxt['text']}\"" if nxt["text"] else ""))
        if tab.url.split("#")[0] != start:
            break
    return clicked, changed, idle


# The same state without the values of form fields: choosing an entry of a dropdown changes its own value, which is not
# the page responding, so the page is judged on everything else.
_STATE_NO_VALUES_JS = _STATE_JS.replace(
    "const values = [...document.querySelectorAll('input,textarea,select')].map(i => i.value + ':' + i.checked);",
    "const values = [];")


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _blocked_request_warning(url: str, methods) -> str:
    """The warning for a request this check aborted.

    A page that calls a service on this machine (Ollama on :11434, a local API) is not an ordinary hotlinked font: the check
    cannot reach that service, so whether the call works is not known. Say so, and tell the model how to find out, because a
    page that swallows a failed call and falls back to something else still looks fine in this check.
    """
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if (parts.hostname or "").lower() in _LOOPBACK_HOSTS and parts.port:
        verbs = "/".join(sorted(methods)) or "GET"
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return (f"the page calls a local service ({parts.scheme}://{host}:{parts.port}{parts.path[:60]}, {verbs}); "
                "this check blocks it, so that call was NOT verified. Send the same request with a shell command and check "
                "the reply; if the page ignores a failed reply and falls back to something else, the page can look "
                "fine while the service is never used. Say in the answer whether the call worked")
    return f"blocked request to an external host: {url[:120]}"


# What the check's own file server answers for an address it does not have: its error page, as a page that reads the
# reply and throws or logs it shows it ("Error response", "Error code: 404").
_STATIC_ERROR_PAGE = re.compile(
    r"^(?:Error:\s*)?(?:(?:<!doctype\s+html>\s*)?<html\b[\s\S]*?<title>\s*Error response\s*</title>"
    r"|Error response\s+Error code:\s*(?:404|405|501)\b.*Message:)", re.IGNORECASE)
# Only this longer form comes from an undecided/noncommittal navigation control.
# A committal action button doing nothing is still a concrete failure, even
# when unrelated backend/telemetry requests were blocked during page load.
_NOTHING_HAPPENED = re.compile(
    r"^clicking the first control .* changed nothing on the page, and no other control that was tried changed it either$")


def _set_aside_missing_backend_effects(failures: list, warnings: list, out: dict, asked: set) -> None:
    """Failures that follow from the missing backend are not failures of the page.

    The page asked its own server for data and this check, which serves files only, could not answer. An error that
    consists of that address and its missing-response status, one that quotes the check's own error-page signature,
    or an undecided navigation control is inconclusive. Concrete action failures and unrelated exceptions stay."""
    if not asked:
        return
    keep, moved = [], []
    for item in failures:
        is_error = item.startswith(("page error: ", "console error: "))
        message = item.partition(": ")[2] if is_error else ""
        names_route = any(re.fullmatch(
            r"(?:Error:\s*)?" + re.escape(path) + r"(?:\?[^\s]*)?\s*(?:->|:|returned|HTTP|status)\s*"
            r"(?:404|405|501)(?:\s+(?:Not Found|Method Not Allowed|Not Implemented))?", message,
            re.IGNORECASE) for path in asked) if is_error else False
        quotes_error_page = is_error and bool(_STATIC_ERROR_PAGE.search(message))
        nothing_happened = bool(_NOTHING_HAPPENED.match(item))
        if names_route or quotes_error_page or nothing_happened:
            moved.append(item)
        else:
            keep.append(item)
    if not moved:
        return
    failures[:] = keep
    warnings.extend(f"{item} (follows from the server call this check could not answer; not verified)" for item in moved)
    out["unavailable"] = "the page depends on its own server, which this check does not run; its behaviour was not verified"


def _set_aside_blocked_call_effects(failures: list, warnings: list, out: dict, blocked: list) -> None:
    """A first control that does nothing after the page's own fetch to an external host was blocked.

    The check blocks every external host, so data the page asks for never arrives and a click has nothing to show."""
    if not blocked:
        return
    keep, moved = [], []
    for item in failures:
        (moved if _NOTHING_HAPPENED.match(item) else keep).append(item)
    if not moved:
        return
    failures[:] = keep
    warnings.extend(f"{item} (the page's call to {blocked[0][:80]} was blocked by this check; not verified)" for item in moved)
    out["unavailable"] = "the page fetches data from an external host, which this check blocks; its behaviour was not verified"


def _web_worker(root: Path, page: str, timeout: float, deny, out: dict,
                click_steps: int = CLICK_THROUGH_STEPS, backend: bool = False,
                executable: str | None = None) -> None:
    from playwright.sync_api import sync_playwright

    failures, warnings, console = [], [], []
    backend_asked: list[str] = []       # same-origin fetch/XHR paths the static server could not answer
    backend_texts: list[str] = []       # the status line text of those answers ("File not found")
    backend_codes: list[int] = []       # and their status codes (404)
    console_where: dict[int, str] = {}  # failure index -> the url a console error came from
    external: list[str] = []
    external_fetch: list[str] = []      # blocked external urls the page asked for with fetch/XHR (data it never got)
    external_methods: dict[str, set] = {}   # blocked url -> the HTTP methods the page tried
    external_scripts: list[str] = []
    dialogs: list[str] = []
    effects: list[str] = []   # visible effects that are not a change of the page: dialogs, downloads, new tabs
    cancelled = out.setdefault("cancelled", threading.Event())
    if cancelled.is_set():
        return
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(root, deny))
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    out["server"] = server   # so a timed-out check can still shut it down
    browser = None
    try:
        with sync_playwright() as p:
            if cancelled.is_set():
                return
            # A unique command-line marker identifies only this check's browser
            # tree, including a browser still starting when the timeout fires.
            out["browser_marker"] = f"--agent8088-smoke-check={uuid.uuid4().hex}"
            browser = p.chromium.launch(executable_path=executable, args=[out["browser_marker"]])
            out["browser_started"] = True
            if cancelled.is_set():
                return
            context = browser.new_context(accept_downloads=False, permissions=[],
                                          service_workers="block",
                                          viewport={"width": 1280, "height": 800})
            # WebSockets are not HTTP requests, so the route below cannot stop
            # them; close each one before it connects.
            block_websockets = getattr(context, "route_web_socket", None)
            if not callable(block_websockets):
                raise RuntimeError("Playwright lacks WebSocket interception; upgrade Playwright before checking pages")
            block_websockets("**/*", lambda ws: ws.close())

            def route(request_route):
                url = request_route.request.url
                if url.startswith((origin, "data:", "blob:", "about:")):
                    request_route.continue_()
                else:
                    if url not in external:
                        external.append(url)
                    if request_route.request.resource_type in ("fetch", "xhr") and url not in external_fetch:
                        external_fetch.append(url)
                    external_methods.setdefault(url, set()).add(request_route.request.method)
                    if request_route.request.resource_type == "script" and url not in external_scripts:
                        external_scripts.append(url)
                    request_route.abort()

            context.route("**/*", route)
            backend_marker = f"agent8088-backend-json-{uuid.uuid4().hex}"
            if backend:
                context.add_init_script("(" + _BACKEND_JSON_ERRORS_JS + ")(" + json.dumps(backend_marker) + ")")
            tab = context.new_page()
            tab.set_default_timeout(timeout * 1000)
            # alert()/confirm() is a visible effect of a click; dismiss it so the
            # page does not hang waiting for an answer.
            tab.on("dialog", lambda dialog: (dialogs.append(dialog.message[:80]),
                                             effects.append("dialog"), dialog.dismiss()))
            tab.on("download", lambda download: effects.append("download"))
            tab.on("filechooser", lambda chooser: effects.append("file chooser"))
            tab.on("popup", lambda popup: effects.append("new tab"))

            def own(url: str) -> bool:
                return not url or url.startswith((origin, "data:", "blob:", "about:"))

            def on_page_error(error):
                message = str(error).strip()
                tag = f" [{backend_marker}]"
                if backend and message.endswith(tag):
                    detail = message[:-len(tag)][:200]
                    warnings.append(f"page error: {detail} (the reply of a server this check could not run; not counted)")
                elif backend and (message.lower() in backend_texts or _is_status_code_error(message, backend_codes)):
                    # Matching words alone cannot prove causality: an app can
                    # throw the same text independently. Never call that a pass.
                    warnings.append(f"page error: {message[:200]} (possibly a missing backend reply; not verified)")
                    out["unavailable"] = "a page error matched a missing backend reply; its cause was not verified"
                else:
                    failures.append(f"page error: {message[:200]}")

            tab.on("pageerror", on_page_error)

            def on_console(message):
                if message.type != "error":
                    return
                where = (message.location or {}).get("url", "")
                text = message.text[:200]
                console.append(f"error: {text}" + (f" ({where.replace(origin, '')})" if where and own(where) else ""))
                if own(where):
                    console_where[len(failures)] = where.replace(origin, "")
                    failures.append(f"console error: {text}")

            def on_response(response):
                if response.url.startswith(origin) and response.status >= 400:
                    path = response.url.replace(origin, "")
                    if (backend and response.status in _BACKEND_STATUSES
                            and response.request.resource_type in ("fetch", "xhr")
                            and _is_route(path)):
                        # The page asked its own server for data; this check serves files only, so the
                        # backend is not running and a 404 or 405 says nothing about the page.
                        backend_asked.append(path)
                        effects.append("server request")
                        backend_codes.append(response.status)
                        if response.status_text:
                            backend_texts.append(response.status_text.strip().lower())
                        warnings.append(
                            f"the page asked the server for {path.split('?')[0]} ({response.request.method}, {response.status}); "
                            "this check serves static files only, so the backend was not running and that call was NOT "
                            "verified. Start the server and send the same request with a shell command to see what it "
                            "returns, and in the page call the server after a click and handle a failure quietly, so the "
                            "page loads cleanly without it. Say in your answer that the page's behaviour with its backend "
                            "was not verified")
                        return
                    failures.append(f"missing or failing file: {path} returned {response.status}")

            tab.on("console", on_console)
            tab.on("response", on_response)
            tab.on("requestfailed", lambda r: failures.append(
                f"request failed: {r.url.replace(origin, '')}") if r.url.startswith(origin) else None)
            try:
                tab.goto(f"{origin}/{page}", wait_until="load")
            except Exception as error:  # noqa: BLE001
                failures.append(f"the page did not load: {str(error).splitlines()[0][:160]}")
            else:
                tab.wait_for_timeout(300)
                control = tab.evaluate(_FIRST_CONTROL_JS)
                if control is None:
                    warnings.append("no visible button or control found to click")
                elif control["blocked"]:
                    failures.append(
                        f"the first control ({control['label']}"
                        + (f" \"{control['text']}\"" if control['text'] else "")
                        + f") is covered by {control['blocker']}, so a click never reaches it")
                else:
                    is_select = str(control["label"]).startswith("select")
                    state_js = _STATE_NO_VALUES_JS if is_select else _STATE_JS
                    before = tab.evaluate(state_js)
                    shots_before = _canvas_shots(tab)
                    effects_before = len(effects)
                    if is_select:
                        # Choose another entry; if that is not possible, a click is all there is.
                        try:
                            picked = tab.evaluate(_CHANGE_SELECT_JS, [control["x"], control["y"]])
                        except Exception:  # noqa: BLE001
                            picked = False
                        if not picked:
                            tab.mouse.click(control["x"], control["y"])
                    else:
                        tab.mouse.click(control["x"], control["y"])
                    tab.wait_for_timeout(400)
                    try:
                        after = tab.evaluate(state_js)
                    except Exception:  # noqa: BLE001 -- the click navigated away: that is a change
                        after = None
                    described = (f"({control['label']}"
                                 + (f" \"{control['text']}\"" if control['text'] else "") + ")")
                    same = after == before
                    canvas_unsure = False
                    if same and shots_before != []:
                        # A canvas is on the page and its readback may be blank (WebGL): compare what it shows.
                        shots_after = _canvas_shots(tab) if shots_before is not None else None
                        if shots_before is None or shots_after is None:
                            canvas_unsure = True
                        elif shots_after != shots_before:
                            same = False
                    changed = 0 if same else 1
                    undecided = False   # a control that may do nothing by design; judged after the click-through
                    if same and dialogs:
                        warnings.append(f"the first control opened a popup: \"{dialogs[0]}\"")
                    elif same and len(effects) > effects_before:
                        changed = 1     # a download, a file chooser or a new tab is something happening
                    elif same and canvas_unsure:
                        # Not "changed nothing": the pixels could not be compared, so the click is neither failed nor passed.
                        warnings.append(
                            f"clicking the first control {described} could not be judged, because the page draws to a "
                            "canvas that could not be compared before and after the click; whether it did anything is "
                            "NOT verified. Look at a screenshot taken after the click to see")
                    elif same and control.get("committal", True):
                        # A button that must act, and nothing happened: the page is not working.
                        failures.append(f"clicking the first control {described} changed nothing on the page")
                    elif same:
                        undecided = True
                    if after is not None and click_steps > 0:
                        _, more, idle = _click_through(
                            tab, click_steps, min(timeout * 0.5, 12.0), failures,
                            [f"{control['label']}|{control['text']}|"
                             f"{round(control['x'] / 40)},{round(control['y'] / 40)}"], effects)
                        changed += more
                        # Later controls can depend on what was clicked before, so they only warn.
                        warnings.extend(f"clicking {item} changed nothing on the page" for item in idle[:3])
                    if undecided:
                        if changed == 0:
                            failures.append(f"clicking the first control {described} changed nothing on the page,"
                                            " and no other control that was tried changed it either")
                        else:
                            warnings.append(f"the first control {described} changed nothing "
                                            f"({changed} other control{'s' if changed != 1 else ''} did)")
            if backend_asked:
                # The browser also logs "Failed to load resource" for each of those requests.
                asked = {a.split("?")[0] for a in backend_asked}
                failures[:] = [item for i, item in enumerate(failures)
                               if not (i in console_where and console_where[i].split("?")[0] in asked
                                       and item.startswith("console error: Failed to load resource"))]
                _set_aside_missing_backend_effects(failures, warnings, out, asked)
            if external_fetch:
                _set_aside_blocked_call_effects(failures, warnings, out, external_fetch)
            if external_scripts:
                # A blocked script may explain a missing global, but cannot
                # prove that the application is correct. Fonts/images alone
                # never excuse a local JavaScript error.
                keep = []
                uncertain = []
                for item in failures:
                    if item.startswith(("page error", "console error")) and _EXTERNAL_SYMPTOM.search(item):
                        uncertain.append(item)
                        warnings.append(f"{item} (possibly caused by a blocked external script; not verified)")
                    else:
                        keep.append(item)
                failures[:] = keep
                if uncertain and not failures:
                    out["unavailable"] = "blocked external scripts prevented verification of JavaScript behavior"
            for url in external[:MAX_ITEMS]:
                warnings.append(_blocked_request_warning(url, external_methods.get(url, ())))
            if len(external) > MAX_ITEMS:
                warnings.append(f"... and {len(external) - MAX_ITEMS} more external requests")
            out.update(failures=failures, warnings=warnings, console=console)
    except Exception as error:  # noqa: BLE001
        out["error"] = str(error).splitlines()[0][:200] if str(error) else type(error).__name__
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:  # noqa: BLE001
            pass
        server.shutdown()
        server.server_close()


def _abandon(out: dict, started: float) -> None:
    """A check that timed out must not leave its server or browser behind."""
    cancelled = out.get("cancelled")
    if cancelled is not None:
        cancelled.set()
    server = out.get("server")
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    marker = out.get("browser_marker")
    if not marker:
        return
    try:
        import psutil
        me = psutil.Process()
        for child in me.children(recursive=True):
            try:
                if marker in child.cmdline():
                    for sub_proc in child.children(recursive=True):
                        sub_proc.kill()
                    child.kill()
            except psutil.Error:
                continue
    except ImportError:
        pass


# Known browser startup failures. A check that hangs after startup has an unknown cause instead.
_ENVIRONMENT_NOTES = ("Chromium is not installed", "the browser could not run")

UNAVAILABLE_GUIDANCE = (
    "The browser check was unavailable, so how the page looks and behaves was NOT verified. A timeout alone cannot "
    "distinguish a page defect from an environment problem. Do not build DOM or browser emulators (Node or VM scripts that stub document, fetch or "
    "canvas) to stand in for it: they cost many turns and still cannot show the page. Instead run `node --check` on each "
    "script, re-read the HTML for ids and script paths that do not match, test any pure logic in one small file, and say "
    "plainly in your answer that browser behavior was not verified and which file the user should open to confirm.")
UNAVAILABLE_GUIDANCE_SHORT = ("Browser verification is still unavailable (see the earlier note): do not build emulators; "
                              "say in your answer that browser behavior was not verified.")


def environment_unavailable(report: Report) -> bool:
    """Chromium is missing or could not start; a page timeout is not proof of either."""
    return (report.kind == "web" and report.status == UNAVAILABLE
            and str(report.note).startswith(_ENVIRONMENT_NOTES))


def browser_unavailable(report: Report) -> bool:
    """Include page hangs, without claiming their cause is the machine."""
    return (environment_unavailable(report) or (report.kind == "web" and report.status == UNAVAILABLE
            and str(report.note).startswith(("the browser check did not finish", "the browser check could not finish"))))


def check_web_page(path: Path, timeout: float = DEFAULT_TIMEOUT,
                   deny: Callable[[str], bool] | None = None,
                   click_steps: int | None = None) -> Report:
    path = Path(path)
    if not path.is_file():
        return Report("web", str(path), FAIL, ["the file does not exist"])
    executable = chromium_executable()
    if executable is None:
        return Report("web", str(path), UNAVAILABLE,
                      note="Chromium is not installed for Agent8088, so no page can be loaded in a browser on this machine; "
                           "install it with `python -m playwright install chromium`")
    out: dict = {"cancelled": threading.Event()}
    # A fresh thread: Playwright's sync API refuses to run inside a running event loop.
    root = serve_root(path)
    page_url = path.relative_to(root).as_posix() if root in path.parents else path.name
    started = time.time()
    steps = CLICK_THROUGH_STEPS if click_steps is None else max(0, click_steps)
    worker = threading.Thread(target=_web_worker, args=(root, page_url, timeout, deny, out, steps, has_backend(root, path), executable),
                              daemon=True)
    worker.start()
    worker.join(timeout + 15)
    if worker.is_alive():
        _abandon(out, started)
        return Report("web", str(path), UNAVAILABLE, note=f"the browser check did not finish in {timeout + 15:.0f}s")
    if "error" in out:
        cause = "the browser check could not finish" if out.get("browser_started") else "the browser could not run"
        return Report("web", str(path), UNAVAILABLE, note=f"{cause}: {out['error']}")
    failures = list(dict.fromkeys(out.get("failures", [])))
    status = FAIL if failures else UNAVAILABLE if out.get("unavailable") else PASS
    return Report("web", str(path), status, failures, out.get("warnings", []), out.get("console", []),
                  note=out.get("unavailable", ""))


# --- scripts: static only --------------------------------------------------------------------------

_CRASH = re.compile(r"Traceback \(most recent call last\)|SyntaxError|ReferenceError|"
                    r"Cannot find module|ModuleNotFoundError|ImportError", re.IGNORECASE)
_EXIT_NONZERO = re.compile(r"Command exited with status ([1-9]\d*)")
# A script meant for a page (loaded by a <script> tag) fails under Node the moment it
# touches a browser global. That says nothing about the script, so it is not a crash.
_BROWSER_GLOBAL = re.compile(
    r"ReferenceError: (?:window|document|navigator|localStorage|sessionStorage|location|alert|"
    r"requestAnimationFrame|cancelAnimationFrame|HTMLElement|Image|Audio|AudioContext|Element|"
    r"customElements|screen|history) is not defined")


OUTPUT_CLIP = 400   # characters kept from each end of a script's start-up output


def clip_output(output: str, limit: int = OUTPUT_CLIP) -> str:
    """The first and last `limit` characters of an output, so a long one stays readable."""
    text = (output or "").strip()
    if len(text) <= 2 * limit:
        return text
    return text[:limit] + "\n[...]\n" + text[-limit:]


# What a server that cannot start in the probe's surroundings says: a database or log file it must create next to
# itself in a read-only copy, or a port that is already taken.
_START_ENVIRONMENT = re.compile(
    r"unable to open database file|attempt to write a readonly database|readonly database|read-only file system"
    r"|errno 30\b|\[errno 13\]|permission denied|eacces|erofs|address already in use|eaddrinuse"
    r"|only one usage of each socket|errno 98\b|errno 10048|winerror 10048|winerror 10013", re.I)

# The last line of a traceback or error that is about the place the script was started in
# (a read-only copy, an input or output path, a missing argument) and not about the script.
_ENVIRONMENT_FINAL = re.compile(
    r"^(?:PermissionError|FileNotFoundError|IsADirectoryError|NotADirectoryError|EOFError"
    r"|OSError: \[(?:Errno (?:1|2|13|30)|WinError (?:2|3|5|19|32))\]|Error: (?:EROFS|EACCES|ENOENT|EPERM))"
    r"|read-only file system|no such file or directory|permission denied|access is denied"
    r"|\[winerror (?:2|3|5|19|32)\]",
    re.IGNORECASE)
# The note the sandbox appends when a command tried to write where it may not. It is about the
# place the command ran in, never about the script, so it is not part of the error to judge.
_SANDBOX_NOTE = re.compile(r"\n?\[sandbox\][\s\S]*$")


_ERROR_LINE = re.compile(r"^\s*(?:Uncaught\s+)?(?:[\w.]*(?:Error|Exception)\b|panic:|Error:)", re.IGNORECASE)


def _error_line(output: str) -> str:
    """The line that names the error (`ReferenceError: x is not defined`) rather than a stack frame after it."""
    for line in output.strip().splitlines():
        if _ERROR_LINE.match(line) and not line.strip().startswith("Command exited"):
            return line.strip()
    return _final_line(output)


def _final_line(output: str) -> str:
    lines = [line.strip() for line in output.strip().splitlines()
             if line.strip() and not line.strip().startswith("Command exited")]
    return lines[-1] if lines else ""


_MISSING_MODULE = re.compile(
    r"ModuleNotFoundError: No module named ['\"]([\w.]+)['\"]|Error: Cannot find module ['\"]([A-Za-z@][\w./@-]*)['\"]")


def _missing_installed_module(output: str, path: Path) -> str:
    """The third-party package the check's interpreter lacks, or "".

    The check starts the script with its own python or node, which may not be the one the script was written for
    (a virtualenv, another install). A missing package then says nothing about the script. A module that is a
    sibling file or folder of the script is the script's own import, and stays a crash."""
    # In a chained traceback the terminal exception is the failure. Earlier
    # handled import failures (or printed diagnostic text) must not hide it.
    errors = [line.strip() for line in _SANDBOX_NOTE.sub("", output).splitlines()
              if _ERROR_LINE.match(line)]
    match = _MISSING_MODULE.fullmatch(errors[-1]) if errors else None
    name = (match.group(1) or match.group(2)) if match else ""
    if not name:
        return ""
    top = name.split(".")[0] if match.group(1) else name.split("/")[0]
    folder = path.parent
    if any((folder / (top + suffix)).exists() for suffix in ("", ".py", ".js", ".mjs", ".cjs")):
        return ""
    return name


# What the harness or the sandbox returns when a command never ran: its own "Error: ..." text (a sandbox that cannot
# start, a workspace it cannot copy or reach, a path the operating system refused) or a sandbox-unavailable notice.
# A script's own error output ends with the "Command exited with status N" line the shell adds, so it never matches.
_NOT_STARTED = re.compile(
    r"^(?:Error:|(?:WSL|Docker|Native|OS) sandbox(?: is)? (?:unavailable|not available|could not)|"
    r"No (?:usable )?sandbox|Sandbox (?:required|unavailable))", re.IGNORECASE)


def _never_started(output: str) -> str:
    """Why the command never started, from the harness's own wording, or ""."""
    text = (output or "").strip()
    if not text or _EXIT_NONZERO.search(text):
        return ""
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not _NOT_STARTED.match(first):
        return ""
    return first.removeprefix("Error:").strip()[:140] or "no output"


def _run_briefly(path: Path, run: Callable[[str, int], str],
                 unavailable: list[str] | None = None,
                 captured: list[str] | None = None,
                 soft: list[str] | None = None) -> list[str]:
    """Start the script with --help in the sandbox; return crash findings.

    Only a crash on startup counts. Printing usage, finishing, or still running
    when the short clock ends are all fine, and a missing sandbox is no finding.
    `captured`, when given, receives the clipped output of a start that reported
    a crash, so a failure can be diagnosed from what the script actually printed.

    The start happens in a read-only copy with no arguments, so a script that does its
    work when started (builds a file, reads an input) can fail there for reasons that say
    nothing about it. With `soft` given, such a start (a bare non-zero exit with no
    error text, or an error about a path, permission or read-only file system) is
    reported there as "not verified" instead of as a crash. An error about the code itself
    (a syntax, import, name or type error) is a crash either way.
    """
    program = "python" if path.suffix.lower() in PYTHON_SUFFIXES else "node"
    try:
        output = str(run(f"{program} {shlex.quote(path.name)} --help", 10) or "")
    except (OSError, ValueError) as exc:
        output = f"Error: {exc}"
    if "timed out" in output.lower():
        return []
    reason = _never_started(output)
    if reason:
        # The harness or the sandbox failed before the script ran, so nothing about the script was learned. Counting
        # it as "starts without crashing" once turned a sandbox error into a pass and a PARTLY VERIFIED verdict.
        note = f"the check could not start the script ({reason}); whether it works was not verified"
        if captured is not None:
            captured.append(clip_output(output))
        if soft is not None:
            soft.append(note)
        elif unavailable is not None:
            unavailable.append(note)
        return []
    if program == "node" and _BROWSER_GLOBAL.search(output):
        if unavailable is not None:
            unavailable.append("parses; browser context is required; startup was not verified")
        return []
    crashed = _CRASH.search(output)
    exited = _EXIT_NONZERO.search(output)
    if crashed or (exited and "usage" not in output.lower()):
        last = [line for line in output.strip().splitlines() if line.strip()]
        if captured is not None:
            captured.append(clip_output(output))
        final = _final_line(_SANDBOX_NOTE.sub("", output))
        missing = _missing_installed_module(output, path)
        if soft is not None and missing:
            soft.append(f"the interpreter this check uses has no module '{missing}', so the script could not be started here"
                        "; whether it works was not verified")
            return []
        # A check script that starts the work as a child process prints the child's error and then its own lines,
        # so the last line is not the error. Seen in a benchmark run: a script that ran the scraper and then read its
        # output file ended on the scraper's "PermissionError: ... 'products.csv'" in the read-only copy, and was
        # reported as crashed. The last error line is judged as well as the last line.
        errors = [line.strip() for line in _SANDBOX_NOTE.sub("", output).splitlines() if _ERROR_LINE.match(line)]
        last_error = errors[-1] if errors else ""
        # `urljoin("--help", "products/page1.html")` drops the argument and leaves a relative address, so the error
        # no longer shows --help: "unknown url type: 'products/page1.html'". Seen in the same run.
        if "--help" in final or (last_error.startswith("ValueError: unknown url type")
                                 and "://" not in last_error):
            # The script took the probe's own argument as its input (an address, a file name) and stopped on that
            # value: "unknown url type: '--help/products/page1.html'". That says nothing about its code. Seen in a
            # benchmark run, on a scraper that had just run correctly against the real server.
            if soft is not None:
                soft.append("it took --help as its input when started with it, so its startup was not verified")
            return []
        environment = _ENVIRONMENT_FINAL.search(final) or (last_error and _ENVIRONMENT_FINAL.search(last_error))
        if soft is not None and ((not crashed) or environment):
            status = exited.group(1) if exited else "?"
            shown = final if _ENVIRONMENT_FINAL.search(final) or not last_error else last_error
            soft.append(f"it exited with status {status} when started without arguments in a read-only copy"
                        + (f" ({shown[:100]})" if crashed else "") + "; whether it works was not verified")
            return []
        # The error itself, not the harness's own "Command exited" line that follows it.
        named = _error_line(_SANDBOX_NOTE.sub("", output))
        return [f"the script crashed when started: {named[:160] or (last[-1][:160] if last else 'non-zero exit')}"]
    return []


# --- servers: does it actually come up --------------------------------------------------

# Patterns that LISTEN. Only these (plus a declared port, below) justify
# starting a script in the background: a framework import or a --port flag alone
# says "probably a server" but a client utility can carry either, and a false
# positive here means the harness starts a process it was never asked to start.
_LISTENS = re.compile(
    r"serve_forever\s*\("
    r"|\.listen\s*\("
    r"|\bapp\.run\s*\("
    r"|\buvicorn\.run\s*\("
    r"|\bgunicorn\b"
    r"|\b(?:HTTPServer|TCPServer|ThreadingHTTPServer|ThreadingTCPServer|UDPServer)\s*\("
    r"|\bcreateServer\s*\(", re.IGNORECASE)

# Weaker "this is meant to serve" signals: a server framework, or a --port
# argument. Worth reporting a server as unverified for, never worth starting it.
_SERVER_FRAMEWORKS = re.compile(
    r"\b(?:import|from)\s+(?:flask|fastapi|uvicorn|gunicorn|tornado|bottle|sanic|"
    r"cherrypy|aiohttp|starlette)\b"
    r"|\brequire\s*\(\s*['\"](?:express|koa|fastify|hono|polka|restify)['\"]"
    r"|\bfrom\s+['\"](?:express|koa|fastify|hono|polka|restify)['\"]"
    r"|\bimport\s+(?:express|koa|fastify|hono|polka|restify)\b"
    r"|add_argument\(\s*['\"]--port['\"]", re.IGNORECASE)

# Where a port number can hide in server source. Every alternative still has to
# land on a literal number: a port read from argv or the environment with no
# visible default stays unknown rather than guessed.
_PORT_HINTS = (
    re.compile(r"\bport\s*[=:]\s*(\d{2,5})\b", re.IGNORECASE),          # port=8000, PORT = 3000
    re.compile(r"\.listen\s*\(\s*(\d{2,5})\b"),                          # app.listen(3000)
    re.compile(r"['\"]--port['\"][^)\n]{0,80}?default\s*=\s*(\d{2,5})"),  # argparse --port default=8000
    re.compile(r"get(?:env)?\(\s*['\"]PORT['\"]\s*,\s*['\"]?(\d{2,5})", re.IGNORECASE),  # environ.get("PORT", 5000)
    re.compile(r"env\.PORT\b[^|\n]{0,20}\|\|\s*(\d{2,5})\b", re.IGNORECASE),            # process.env.PORT || 3000
    re.compile(r"\(\s*['\"][^'\"]*['\"]\s*,\s*(\d{2,5})\s*\)"),           # ("127.0.0.1", 8000), ('', 8000)
)


def looks_like_server(source: str) -> bool:
    """Whether the source is meant to serve connections somehow.

    A listening call, a server framework, or a declared --port argument
    counts. A file merely named serve.py does not: names are the model's to
    choose and prove nothing about the code.
    """
    return bool(_LISTENS.search(source) or _SERVER_FRAMEWORKS.search(source))


def server_port(source: str) -> int | None:
    """The port this source will listen on, or None when it cannot be known.

    The boot probe runs only when both a listening call and a concrete port
    number are visible in the source. A framework entry point that reads its
    port from an environment variable with no default, or .listen() with no
    number, gets None -- starting it would prove nothing about a port we
    could not name, so it is reported as unverified instead.
    """
    if not _LISTENS.search(source):
        return None
    for hint in _PORT_HINTS:
        found = hint.search(source)
        if found:
            port = int(found.group(1))
            if 1 <= port <= 65535:
                return port
    return None


# The probe itself: one program, run by the sandbox's own python, that starts
# the app, waits for the declared port, and stops the app. It travels
# base64-encoded because cmd.exe ends a command at its first newline and
# neither shell survives quoting a multi-line program -- the same trick the
# engine uses for its sandbox snippets. %r/%d are filled in by _boot_command;
# the snippet must therefore contain no other % character.
_BOOT_SNIPPET = """import os, signal, socket, subprocess, sys, threading, time
program, script, port, wait = %r, %r, %d, %r
# This check must run inside the sandbox, where the app's port will live.
# A pre-existing service says nothing about whether our child can bind it.
try:
    socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
except OSError:
    pass
else:
    print("BOOT:OCCUPIED")
    raise SystemExit(0)
try:
    proc = subprocess.Popen([program, script], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            **({"start_new_session": True}
                                if sys.platform != "win32" else {}))
except OSError as error:
    print("BOOT:NOTSTARTED " + str(error)[:160])
    raise SystemExit(0)
log = []
try:
    def _drain():
        # read1, not read: read(n) blocks until n bytes arrive, and a chatty
        # server would block on a full pipe instead of serving.
        try:
            while True:
                chunk = proc.stderr.read1(4096)
                if not chunk:
                    break
                log.append(chunk)
        except Exception:
            pass
    threading.Thread(target=_drain, daemon=True).start()
    verdict = "REFUSED"
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            verdict = "DIED"
            break
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            verdict = "SERVING"
            break
        except OSError:
            time.sleep(0.25)
finally:
    # Whatever path got here -- serving, refused, dead, or an exception in
    # between -- the process this probe started must not survive it.
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass
    try:
        proc.stderr.close()
    except Exception:
        pass
tail = b"".join(log)[-400:].decode("utf-8", "replace").strip().splitlines()
print("BOOT:" + verdict + (": " + tail[-1][:160] if verdict == "DIED" and tail else ""))
"""


def _boot_command(program: str, script: str, port: int, wait: float) -> str:
    """One sandbox command that starts the app, waits for its port, and stops it.

    The stop is inside the command, in a finally, so the app cannot outlive the
    probe on any path the command itself can take; a timeout or cancellation on
    this side kills the command's whole process tree through the sandbox
    runner. That is why app_check holds no process of its own to leak.
    """
    code = _BOOT_SNIPPET % (program, script, port, wait)
    encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
    loader = ("import base64;exec(compile(base64.b64decode("
              f"'{encoded}').decode('utf-8'),'<boot>','exec'))")
    return f'python -c "{loader}"'


def _boot_report(path: Path, program: str, port: int,
                 run: Callable[[str, int], str]) -> Report:
    """Start the script as a server in the sandbox and report whether it came up.

    Serving is a pass; a port that never opens, or a process that exits before
    serving, is a failure -- the run claimed to build a working server. A probe
    that could not run, timed out, or produced no verdict is "unavailable":
    serving was simply not verified, which is never the same as verified.
    """
    command = _boot_command(program, path.name, port, BOOT_WAIT)
    try:
        output = str(run(command, BOOT_RUN_TIMEOUT) or "")
    except Exception as error:  # noqa: BLE001 -- a broken runner is a probe limit, not the app's
        return Report("script", str(path), UNAVAILABLE,
                      note=f"the boot probe could not run: {str(error)[:120]}")
    if "BOOT:" in output:
        # A verdict is printed only after the finally, so cleanup already
        # happened; trust it over the runner's own timeout wording.
        line = output[output.index("BOOT:"):].splitlines()[0].strip()
    elif "timed out" in output.lower():
        return Report("script", str(path), UNAVAILABLE,
                      note="the boot probe did not finish; serving was not verified")
    else:
        line = ""
    if line.startswith("BOOT:SERVING"):
        return Report("script", str(path), PASS,
                      note=f"starts and accepts connections on 127.0.0.1:{port}")
    if line.startswith("BOOT:OCCUPIED"):
        return Report("script", str(path), UNAVAILABLE,
                      note=f"port {port} was already in use before launch; "
                           "the generated server's startup was not verified")
    if line.startswith("BOOT:REFUSED"):
        return Report("script", str(path), FAIL,
                      [f"started but port {port} never accepted a connection "
                       f"within {BOOT_WAIT:.0f}s"])
    if line.startswith("BOOT:DIED"):
        detail = line[len("BOOT:DIED"):].strip(" :")
        if _START_ENVIRONMENT.search(detail):
            # The probe starts it in a read-only copy, with its own port: a server that must create its database
            # file, or finds its port taken, has run into the probe's surroundings and not into a defect.
            return Report("script", str(path), UNAVAILABLE,
                          note=f"the server stopped at start because of where the probe ran it ({detail[:100]}); "
                               "serving was not verified")
        return Report("script", str(path), FAIL,
                      ["the server exited before accepting connections on port "
                       f"{port}" + (f": {detail}" if detail else "")])
    if line.startswith("BOOT:NOTSTARTED"):
        detail = line[len("BOOT:NOTSTARTED"):].strip(" :")
        return Report("script", str(path), UNAVAILABLE,
                      note="the sandbox could not start it" + (f": {detail[:120]}" if detail else ""))
    return Report("script", str(path), UNAVAILABLE,
                  note="the boot probe produced no verdict; serving was not verified")


_SCRIPT_TAG = re.compile(r"<script\b[^>]*\bsrc\s*=\s*[\"']?([^\"'\s>]+)", re.IGNORECASE)


def loaded_by_page(path: Path) -> Path | None:
    """The page that loads this script with a `<script src>`, if one sits in its folder or up to three folders above.

    A script a page loads is written for the browser: it uses the globals its sibling scripts define and the page's own
    elements, so starting it alone under Node fails for reasons that say nothing about it. The page check, which loads
    the real thing, is the check for it."""
    path = Path(path)
    folder = path.parent
    for _ in range(4):
        try:
            pages = []
            for index, entry in enumerate(folder.iterdir()):
                if index >= 256 or len(pages) >= 40:
                    break
                if entry.is_file() and entry.suffix.lower() in WEB_SUFFIXES:
                    pages.append(entry)
        except OSError:
            pages = []
        for page in pages:
            try:
                with page.open(encoding="utf-8", errors="ignore") as stream:
                    text = stream.read(400_000)
            except OSError:
                continue
            for src in _SCRIPT_TAG.findall(text):
                try:
                    url = urlsplit(src)
                    # A CDN script or a different local folder with the same
                    # basename is not evidence that THIS script runs in a page.
                    if url.scheme or url.netloc:
                        continue
                    target = page.parent / unquote(url.path).replace("\\", "/").lstrip("/")
                    if target.resolve() == path.resolve():
                        return page
                except (OSError, ValueError):
                    continue
        if folder.parent == folder:
            break
        folder = folder.parent
    return None


_RELATIVE_IMPORT = re.compile(r"^\s*from\s+\.+[\w.]*\s+import", re.MULTILINE)


def package_member(path: Path, source: str) -> str:
    """The package name when this Python file sits in a package (a folder with `__init__.py`) and imports its siblings
    with relative imports: started alone it fails with "attempted relative import with no known parent package", which
    says nothing about it. Empty when it is not such a file."""
    path = Path(path)
    if path.name != "__init__.py" and not (path.parent / "__init__.py").is_file():
        return ""
    if path.name == "__init__.py" or _RELATIVE_IMPORT.search(source):
        return path.parent.name
    return ""


_GUI_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+(tkinter|Tkinter|turtle|pygame|PyQt5|PyQt6|PySide2|PySide6|wx|kivy|pyglet|arcade)\b",
    re.MULTILINE)


def gui_toolkit(source: str) -> str:
    """The window toolkit a Python script imports at top level, or "". Such a script needs a display to start."""
    match = _GUI_IMPORT.search(source or "")
    return match.group(1) if match else ""


def check_script(path: Path, run: Callable[[str, int], str] | None = None) -> Report:
    path = Path(path)
    if not path.is_file():
        return Report("script", str(path), FAIL, ["the file does not exist"])
    suffix = path.suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            compile(source, str(path), "exec")
        except SyntaxError as error:
            return Report("script", str(path), FAIL,
                          [f"syntax error on line {error.lineno}: {error.msg}"])
        if run is not None:
            member = package_member(path, source)
            if member:
                return Report("script", str(path), UNAVAILABLE,
                              note=f"compiles; it is part of the package {member} and uses relative imports, so it is "
                                   "imported through its package and not started alone")
            port = server_port(source)
            if port is not None:
                # A server is verified by booting it, not by asking it for
                # --help: the boot probe answers the question --help never could.
                return _boot_report(path, "python", port, run)
            toolkit = gui_toolkit(source)
            if toolkit:
                # The sandbox has no display: a window program either cannot import its toolkit there or waits for
                # the short clock, and neither says whether it works. A timed-out start used to read as a pass.
                return Report("script", str(path), UNAVAILABLE, ask=True,
                              note=f"compiles; it opens a window ({toolkit}) and the sandbox has no display, so its "
                                   "startup was not verified. Test its logic without a window, or say it was not run")
            captured: list[str] = []
            soft: list[str] = []
            crash = _run_briefly(path, run, captured=captured, soft=soft)
            if crash:
                return Report("script", str(path), FAIL, crash, output="".join(captured))
            if soft:
                return Report("script", str(path), UNAVAILABLE, note=soft[0], output="".join(captured), ask=True)
            if looks_like_server(source):
                return Report("script", str(path), UNAVAILABLE,
                              note="looks like a server but the port it will listen on "
                                   "could not be determined; boot not verified")
            return Report("script", str(path), PASS, note="compiles and starts without crashing")
        if server_port(source) is not None or looks_like_server(source):
            # No sandbox, so nothing was started: serving is unverified, not passed.
            return Report("script", str(path), UNAVAILABLE,
                          note="no sandbox available; the server was not executed")
        return Report("script", str(path), PASS, note="compiles; not executed")
    if suffix in NODE_SUFFIXES:
        node = shutil.which("node")
        if not node:
            return Report("script", str(path), UNAVAILABLE, note="node is not installed")
        try:
            done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as error:
            return Report("script", str(path), UNAVAILABLE, note=str(error)[:100])
        if done.returncode != 0:
            first = (done.stderr or done.stdout).strip().splitlines()
            return Report("script", str(path), FAIL, [f"syntax error: {first[-1][:160] if first else 'node --check failed'}"])
        if run is not None:
            source = path.read_text(encoding="utf-8", errors="replace")
            port = server_port(source)
            if port is not None:
                return _boot_report(path, "node", port, run)
            page = loaded_by_page(path)
            if page is not None and not looks_like_server(source):
                return Report("script", str(path), UNAVAILABLE,
                              note=f"parses; it is loaded by {page.name} in a browser, so that page is checked "
                                   "instead of starting it alone")
            unavailable = []
            captured: list[str] = []
            soft: list[str] = []
            crash = _run_briefly(path, run, unavailable, captured, soft)
            if crash:
                return Report("script", str(path), FAIL, crash, output="".join(captured))
            if soft:
                return Report("script", str(path), UNAVAILABLE, note=soft[0], output="".join(captured), ask=True)
            if unavailable:
                return Report("script", str(path), UNAVAILABLE, note=unavailable[0])
            if looks_like_server(source):
                return Report("script", str(path), UNAVAILABLE,
                              note="looks like a server but the port it will listen on "
                                   "could not be determined; boot not verified")
            return Report("script", str(path), PASS, note="parses and starts without crashing")
        if run is None and (server_port(path.read_text(encoding="utf-8", errors="replace")) is not None):
            return Report("script", str(path), UNAVAILABLE,
                          note="no sandbox available; the server was not executed")
        return Report("script", str(path), PASS, note="parses; not executed")
    return Report("script", str(path), SKIPPED, note="not a script this check understands")


def check_target(path: Path, timeout: float = DEFAULT_TIMEOUT,
                 deny: Callable[[str], bool] | None = None,
                 run: Callable[[str, int], str] | None = None,
                 click_steps: int | None = None) -> Report:
    """Pick the check from what the path is: a page, a folder with an index page, a script."""
    path = Path(path)
    if path.is_dir():
        for name in ("index.html", "index.htm"):
            if (path / name).is_file():
                return check_web_page(path / name, timeout, deny, click_steps)
        return Report("web", str(path), SKIPPED, note="no index.html in this folder")
    suffix = path.suffix.lower()
    if suffix in WEB_SUFFIXES:
        return check_web_page(path, timeout, deny, click_steps)
    if suffix in PYTHON_SUFFIXES | NODE_SUFFIXES:
        return check_script(path, run)
    return Report("script", str(path), SKIPPED, note="not a page or script")


# --- which files a run produced are worth checking -----------------------------------------------

_HELPER_NAME = re.compile(r"^(?:tmp|temp|scratch|debug)(?:[_-].*)?$")


def is_helper_script(path: Path) -> bool:
    """A throwaway script the model wrote to inspect or patch its own work.

    A single leading underscore (_clean.py, _fix.js), or a name that is tmp, temp,
    scratch or debug alone or followed by _ or -, marks a helper (temperature.py does not). __init__.py and other dunder names are not helpers.
    Starting one with --help or syntax-checking it says nothing about the deliverable,
    and a helper that exits non-zero used to fail the run's smoke test.
    """
    stem = Path(path).stem.lower()
    if stem.startswith("__"):
        return False
    return (stem.startswith("_") and len(stem) > 1) or bool(_HELPER_NAME.match(stem))


# Folders that hold material the run saved for itself (a downloaded docs page, a scraped result), not something it built.
REFERENCE_DIRS = frozenset({"data", "research", "docs", "doc", "cache", "downloads", "download", "reference", "references", "refs",
                            "raw", "scraped", "samples", "fixtures", "tmp", "temp", "scratch"})


def is_reference_page(path: Path, roots: Iterable[Path] = ()) -> bool:
    """A web page sitting in a reference folder: saved source material, not the page the person asked for.

    Only the folders below the project root count: a project that lives under a temp or data directory
    would otherwise have every page of it skipped. With no root to measure from, only the parent folder counts.
    """
    path = Path(path)
    if path.suffix.lower() not in WEB_SUFFIXES:
        return False
    folders = [path.parent.name]
    for root in roots:
        try:
            folders = list(path.parent.relative_to(Path(root)).parts)
            break
        except ValueError:
            continue
    return bool({part.lower() for part in folders} & REFERENCE_DIRS)


def deliverable_targets(written: Iterable[str], roots: Iterable[Path], limit: int = 3,
                        reference_pages: Iterable[str] = ()) -> list[Path]:
    """Pages and runnable scripts this run wrote that exist, pages first, newest last.

    Tests, files under node_modules or a virtualenv, scratch dirs, and the model's own
    throwaway helpers (_fix.py, tmp_check.js) are skipped. A page in a reference folder is skipped only
    when download provenance identifies it as source material and another page was built. Folder names
    alone cannot distinguish a saved document from an authored documentation site or app data page.
    """
    roots = [Path(r) for r in roots]
    found: list[Path] = []
    for raw in written:
        candidates = [Path(raw)] if Path(raw).is_absolute() else [r / raw for r in roots]
        path = next((c for c in candidates if c.is_file()), None)
        if path is None or path in found:
            continue
        parts = {part.lower() for part in path.parts}
        if parts & {"node_modules", ".venv", "venv", "__pycache__", "tests", "test", "__tests__"}:
            continue
        stem = path.stem.lower()
        if stem.startswith("test_") or stem.endswith("_test") or ".test" in path.name.lower():
            continue
        if is_helper_script(path):
            continue
        if path.suffix.lower() in WEB_SUFFIXES | PYTHON_SUFFIXES | NODE_SUFFIXES:
            found.append(path)
    pages = [p for p in found if p.suffix.lower() in WEB_SUFFIXES]
    references = set()
    for raw in reference_pages:
        candidates = [Path(raw)] if Path(raw).is_absolute() else [r / raw for r in roots]
        references.update(p.resolve() for p in candidates if p.is_file())
    built = [p for p in pages if not (p.resolve() in references and is_reference_page(p, roots))]
    pages = built or pages     # only reference pages were written: keep them, there is nothing else to judge
    scripts = [p for p in found if p.suffix.lower() not in WEB_SUFFIXES]
    return (pages + scripts)[:limit]
