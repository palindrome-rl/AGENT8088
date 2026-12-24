"""Flag credential-shaped strings in user input and in files a run wrote.

The vendor-prefix table and the opaque-value shape test follow
NousResearch/hermes-agent (``agent/redact.py``), which keeps bare
hash-and-blob detection to six lines: a long hex string or a long
base64-ish token is flagged whatever it is called, because at the point
it is pasted or written nobody can tell a commit SHA from a password hash
from an API key.

What this is NOT: it does not know which strings are *real* secrets. It
only reports shapes. A false positive costs the user one glance; a false
negative ships a live credential, so the bias here is deliberately
towards reporting.

Deliberately absent: generic ``password = "hunter2"`` rules. They match
half of all config files, and a check that cries wolf every run is a
check everyone learns to ignore.
"""

import re
from urllib.parse import unquote
from pathlib import Path

# Shapes that can only be a credential. Anchored on a literal vendor
# prefix, so precision is high and the length floor does the rest.
_PREFIX_PATTERNS = (
    (r"sk-[A-Za-z0-9_-]{16,}", "API key (sk-)"),
    (r"sk_live_[A-Za-z0-9]{10,}", "Stripe secret key"),
    (r"sk_test_[A-Za-z0-9]{10,}", "Stripe test key"),
    (r"rk_live_[A-Za-z0-9]{10,}", "Stripe restricted key"),
    (r"sk_[A-Za-z0-9_]{16,}", "ElevenLabs / service key"),
    (r"ghp_[A-Za-z0-9]{20,}", "GitHub PAT"),
    (r"github_pat_[A-Za-z0-9_]{20,}", "GitHub fine-grained PAT"),
    (r"gho_[A-Za-z0-9]{20,}", "GitHub OAuth token"),
    (r"ghs_[A-Za-z0-9]{20,}", "GitHub server token"),
    (r"ghu_[A-Za-z0-9]{20,}", "GitHub user token"),
    (r"ghr_[A-Za-z0-9]{20,}", "GitHub refresh token"),
    (r"glpat-[A-Za-z0-9_-]{16,}", "GitLab PAT"),
    (r"gldt-[A-Za-z0-9_-]{16,}", "GitLab deploy token"),
    (r"AKIA[A-Z0-9]{16}", "AWS access key id"),
    (r"ASIA[A-Z0-9]{16}", "AWS temporary access key id"),
    (r"AIza[A-Za-z0-9_-]{30,}", "Google API key"),
    (r"xox[baprs]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"xapp-\d-[A-Za-z0-9-]{10,}", "Slack app-level token"),
    (r"hf_[A-Za-z0-9]{30,}", "HuggingFace token"),
    (r"npm_[A-Za-z0-9]{30,}", "npm token"),
    (r"pypi-[A-Za-z0-9_-]{20,}", "PyPI token"),
    (r"dop_v1_[A-Za-z0-9]{30,}", "DigitalOcean token"),
    (r"SG\.[A-Za-z0-9_-]{20,}", "SendGrid API key"),
    (r"tvly-[A-Za-z0-9]{20,}", "Tavily API key"),
    (r"exa_[A-Za-z0-9]{20,}", "Exa API key"),
    (r"gsk_[A-Za-z0-9]{20,}", "Groq API key"),
    (r"xai-[A-Za-z0-9]{40,}", "xAI API key"),
    (r"ntn_[A-Za-z0-9]{30,}", "Notion integration token"),
    (r"r8_[A-Za-z0-9]{30,}", "Replicate API token"),
    (r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_=-]{4,}){2}", "JSON web token"),
    (r"-----BEGIN[A-Z ]*PRIVATE KEY-----", "Private key"),
    (r"(?:mongodb|postgres(?:ql)?|mysql|redis|amqp)://[^\s:@/]+:[^\s@/]{6,}@",
     "Database connection string with a password"),
)

_COMPILED = tuple((re.compile(p), label) for p, label in _PREFIX_PATTERNS)

# A bare blob with no key name to judge it by. Six lines, from Hermes.
_HEX_RE = re.compile(r"[A-Fa-f0-9]+")
_BLOB_RE = re.compile(r"[A-Za-z0-9_./+=-]+")
_MIXED = (r"[a-z]", r"[A-Z]", r"[0-9]")

_MIN_HEX = 16
_MIN_BLOB = 20
_MIN_MIXED = 12
# Four or more of the same separator in a row: a banner or divider such as `=====` or `-----`.
_RULE_RUN_RE = re.compile(r"([=\-_+/.*#~])\1{3,}")

# A run of digits is never a credential, however long: timestamps, ids and
# counters all look like that. Same reasoning as detect-secrets' digit
# penalty, applied as a plain exclusion.
_DIGITS_ONLY_RE = re.compile(r"[0-9]+")

# Never reported: these are shapes that contain long opaque runs by
# design and are public by nature.
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_PATHY_RE = re.compile(r"^(?:\.{0,2}/|~/)|[A-Za-z0-9_-]\.[a-z]{1,5}$")
# A product and its version, the shape of every User-Agent part: HarborWatch/1.0, Chrome/118.0.0.0,
# Python-urllib/3.11. The name is words, so a random-looking key with a trailing /5.0 does not match.
_PRODUCT_VERSION_RE = re.compile(
    r"[A-Za-z][A-Za-z_-]{2,}[0-9]{0,2}/v?[0-9]+(?:\.[0-9]+){0,3}(?:[-+][\w.]+)?")
_RELATIVE_URL_RE = re.compile(r'''(?<![\w])(?:/[^\s'"<>]+|[\w.-]+\.[A-Za-z]{1,8}\?[^\s'"<>]+)''')
_LINK_VERSION_RE = re.compile(
    r'''(?P<prefix>(?:/[^\s'"<>?]+|[\w.-]+\.[A-Za-z]{1,8})\?(?:[^\s'"<>]*&)?'''
    r'''(?:v|ver|version|rev|build|cb)=)[0-9A-Fa-f]{6,64}(?=[&\s'"<>#)]|$)''')
_USER_AGENT_RE = re.compile(
    r'''["']?User-Agent["']?\s*:\s*(?:["'](?P<quoted>[^"'\r\n]*)["']|(?P<plain>[^\r\n]+))''', re.IGNORECASE)
_UA_PRODUCT_RE = re.compile(r"(?P<name>[A-Za-z][\w-]*)/v?[0-9]+(?:\.[0-9]+){0,3}")
# Plain words joined by slashes, plus signs, dashes or dots: "moves/items/partners", "application/xhtml+xml",
# "atkMult/defMult". No digit, and every part is letters with at most two capitals (a word, a Capitalised
# word or lowerCamel). A random key has digits, or about half its letters in capitals.
_JOINER_RE = re.compile(r"[/+_.\-]")
# A URL up to the next space or closing quote or bracket; judged by the URL rules, not as a pile of tokens.
_URL_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]+")
# A Windows path (`E:\work\batches\pokemon_v19_a8088_or_27_20_2\run1`, or the same with doubled backslashes inside source
# code): a drive or two or more folders joined by backslashes. The folder names are the user's own, often a project or
# batch name with digits, and no credential has two backslashes in it.
_WINDOWS_PATH_RE = re.compile(
    r"(?<![\w\\])(?:[A-Za-z]:\\+|\\{2,}|[\w.~-]+\\+)"
    r"(?:[\w.~-]+(?: +[\w.~-]+)*\\+)*[\w.~-]+\\*")
_WINDOWS_QUOTED_PATH_RE = re.compile(
    r'''(["'])(?P<path>(?:[A-Za-z]:\\+|\\{2,}|[\w.~-]+\\+)[\w. ~\\-]+)\1''')


def _mask_windows_path(match):
    value = match.groupdict().get("path") or match.group(0)
    # A pair of opaque tokens separated by an escaped backslash is not enough
    # evidence of a relative path. Keep those tokens eligible for scanning.
    first = value.split("\\", 1)[0]
    if not re.match(r"^[A-Za-z]:", value) and not value.startswith("\\") and looks_like_opaque_credential(first):
        return match.group(0)
    return " "
OPAQUE_KIND = "Possible credential (opaque string)"
_HASHISH_WORDS = frozenset({
    "sha256", "sha-256", "sha1", "md5", "sha512", "checksum", "digest",
})
_TOKEN_SPLIT_RE = re.compile(r"[^\w./+=:@-]+")
_EDGE_PUNCT = "\"'`()[]{}<>,;!?*"

# `name=value` with no spaces, as a keyword argument or a setting is written (`creationflags=CREATE_NEW_PROCESS_GROUP`).
# The scan keeps `=` inside a token, so the name and its `=` made a long token, and the `=` passed for the base64
# punctuation the blob rule asks for: every long `name=CONSTANT` and `name=some_function_name` in code was reported.
# The value is judged alone when the name is not one a credential goes by; a name like key, token, secret or
# password keeps the whole token judged, as before. Base64 padding (`abc==`, `abc=`) has no name before the `=`.
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][\w.-]{0,63}=(?!=)(?P<value>.+)$")
_CREDENTIAL_NAME_RE = re.compile(r"key|token|secret|pass|pwd|auth|cred|bearer|private", re.IGNORECASE)


def _assigned_value(token: str) -> str:
    """The value of a `name=value` token whose name is not a credential name; any other token unchanged."""
    match = _ASSIGNMENT_RE.match(token)
    if not match:
        return token
    name = token[:token.index("=")]
    if _CREDENTIAL_NAME_RE.search(name):
        return token
    return match.group("value").strip(_EDGE_PUNCT) or token


class Finding:
    """One credential-shaped string. ``masked`` is safe to show or log."""

    __slots__ = ("kind", "masked", "weak")

    def __init__(self, kind, masked, weak=False):
        self.kind = kind
        self.masked = masked
        # Found only because of how the string looks and with no digit in it, so it can only have come through
        # the slash / plus / equals route of the opaque rule: worth one question, not a standing demand.
        self.weak = weak

    def __repr__(self):
        return "Finding(%r, %r)" % (self.kind, self.masked)


def mask(value: str) -> str:
    """First four, last four. Short values are starred out whole.

    A masked secret still has to be useless on its own, so anything under
    twelve characters is not partially revealed.
    """
    value = value.strip()
    if len(value) < 12:
        return "*" * len(value)
    return value[:4] + "..." + value[-4:]


def looks_like_opaque_credential(value: str) -> bool:
    """Credential-like shape for a value with no key name to judge it by.

    Short technical scalars (``CPU``, ``local``, ``max_tokens``) must not
    be reported merely for looking odd, so the bar rises with length.
    The longest rule asks for all three character classes, not two: a
    mixed-case blob with no digit in it is far more often base64 of a
    word than a credential.
    """
    # Ignore decoration at the edges of a banner, including its comment delimiters.
    # Repeated punctuation inside a value can be part of a credential: never split it into short fragments.
    if _RULE_RUN_RE.search(value):
        value = value.strip("=-_+/.*#~")
    if _DIGITS_ONLY_RE.fullmatch(value):
        return False
    if len(value) >= _MIN_HEX and _HEX_RE.fullmatch(value):
        return True
    # A long run of letters alone is an identifier (BaseHTTPRequestHandler), not a
    # key: every real blob of this length carries a digit or base64 punctuation.
    if (len(value) >= _MIN_BLOB and _BLOB_RE.fullmatch(value)
            and re.search(r"[0-9+/=]", value)):
        return True
    if len(value) < _MIN_MIXED:
        return False
    return all(re.search(p, value) for p in _MIXED)


def _wordlike(token: str) -> bool:
    """Words joined by separators, with no digit: text, not a key."""
    if re.search(r"[0-9]", token):
        return False
    parts = [p for p in _JOINER_RE.split(token) if p]
    return bool(parts) and all(p.isalpha() and sum(c.isupper() for c in p) <= 2 for p in parts)


_CODE_SPLIT_RE = re.compile(r"[:=+/.$-]")
_SHORT_NUMBER_RE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,4})?")
# A size or count with its unit, as model names carry them (0.8b, 70b, 4k, 2x).
_QUANTITY_RE = re.compile(r"[0-9]{1,4}[A-Za-z]{1,3}")
# A count with its word, as test labels and debug prints carry them (25ones, 3moves, 10items). Seen in a benchmark
# run: print(f"5 START=25ones: ...") in a browser check, and the run ended "a credential is written in clear text".
_COUNT_WORD_RE = re.compile(r"[0-9]{1,4}[a-z]{2,12}")
# The words inside an identifier: lower, Capitalised, ACRONYM (before a capital+lower), digits.
_IDENTIFIER_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+")
_IDENTIFIER_LETTERS = 0.7           # share of the letters that must sit in words of three or more


# camelCase / PascalCase made of capitalised words, each optionally followed by a small number: selfSpAtkUp2,
# selfAtkUp1SpAtkUp1SpdUp1DefDown1SpDefDown1, getActiveIdx. Every capital starts a word of at least one lowercase letter.
_STRICT_CAMEL_RE = re.compile(r"[A-Za-z]?[a-z]+(?:[A-Z][a-z]+[0-9]{0,2})+")
_CAMEL_WORD_RE = re.compile(r"[A-Z]?[a-z]+")
_CAMEL_MEAN_WORD = 2.5      # a random run of upper/lower pairs averages two letters a word


def _strict_camel(token: str) -> bool:
    if len(token) > 64 or not _STRICT_CAMEL_RE.fullmatch(token):
        return False
    words = _CAMEL_WORD_RE.findall(token)
    return len(words) >= 2 and sum(len(w) for w in words) / len(words) >= _CAMEL_MEAN_WORD


# snake_case made of words and small numbers: test_delete_returns_404_for_missing_note, max_hp_stat_2, get_active_idx_v2.
# At least two real words (letters, three or more), and every other piece a word or a number of up to four digits.
_SNAKE_PIECE_RE = re.compile(r"[a-z]+[0-9]{0,2}|[0-9]{1,4}")


def _snake_case(token: str) -> bool:
    # Upper-case constants follow the same rule (SAVE10_THRESHOLD_CENTS, MAX_RETRIES_3): seen in a shop page whose
    # discount threshold constant was reported as a credential in clear text. Mixed case is not accepted here.
    if token.isupper():
        token = token.lower()
    if len(token) > 80 or "_" not in token or not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", token):
        return False
    pieces = token.split("_")
    if not all(_SNAKE_PIECE_RE.fullmatch(piece) for piece in pieces):
        return False
    return sum(1 for piece in pieces if piece.isalpha() and len(piece) >= 3) >= 2


def _identifier_like(token: str) -> bool:
    """A single identifier in camelCase or snake_case (``raiseSpA2Speed``, ``max_tokens_v2``).

    Most letters must sit in at least two lower/capitalised word-shaped pieces,
    not an unbroken lowercase blob or an uppercase acronym. This is a shape
    heuristic, not proof that the text is a real word or cannot be a secret.

    Strict camelCase made of capitalised words and snake_case made of words and small numbers are code outright."""
    if _strict_camel(token) or _snake_case(token):
        return True
    if len(token) > 40 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
        return False
    if sum(c.isdigit() for c in token) > 2 or (len(token) >= _MIN_HEX and _HEX_RE.fullmatch(token)):
        return False
    if "_" not in token and not re.search(r"[a-z][A-Z]", token):
        return False
    words = _IDENTIFIER_WORD_RE.findall(token.replace("_", " "))
    letters = [w for w in words if w.isalpha()]
    total = sum(len(w) for w in letters)
    meaningful = [w for w in letters if len(w) >= 3 and not w.isupper()]
    return (len(meaningful) >= 2 and total > 0
            and sum(len(w) for w in meaningful) / total >= _IDENTIFIER_LETTERS)


def _code_piece(piece: str) -> bool:
    """One identifier-sized word: letters with at most two digits and four capitals (``effectChance``,
    ``f2b``, ``createElement``), or ALL CAPS, or a size with its unit (``8b``)."""
    if _QUANTITY_RE.fullmatch(piece or "") or _COUNT_WORD_RE.fullmatch(piece or ""):
        return True
    if not piece or len(piece) > 24 or not re.fullmatch(r"[A-Za-z_]\w*", piece):
        return False
    if sum(c.isdigit() for c in piece) > 2:
        return False
    return piece.isupper() or sum(c.isupper() for c in piece) <= 4


def _codelike(token: str) -> bool:
    """Source code that happens to be one token: ``effectChance:30``, ``d=document.createElement``,
    ``a.b.c``. Every part between the separators is a short identifier or a short number, so there is no
    run long enough or random enough to be a key (a random 20 character part has far more than two digits
    or four capitals)."""
    if not _CODE_SPLIT_RE.search(token):
        return False
    pieces = [p for p in _CODE_SPLIT_RE.split(token) if p]
    return bool(pieces) and all(_SHORT_NUMBER_RE.fullmatch(p) or _code_piece(p) for p in pieces)


# Subresource / lockfile integrity values (`sha512-<base64>==`): public checksums of a download, not secrets.
_INTEGRITY_RE = re.compile(r"sha(?:1|256|384|512)-[A-Za-z0-9+/]+={0,2}")

# A hex value its own label calls a digest: `"sha256": "<hex>"`, `checksum = <hex>`, `file_hash: <hex>`.
# Only the exact lengths hashes have (MD5, SHA-1, SHA-224, SHA-256, SHA-384, SHA-512), and never behind a
# label that also names a key, token, password, salt or secret: a hash of a password is still worth a look.
# A bare hex string with no label is still reported; the module docstring says why.
_DIGEST_LENGTHS = frozenset({32, 40, 56, 64, 96, 128})
_DIGEST_LABEL_RE = re.compile(
    r"""(?P<label>(?<![\w-])[\w-]*?(?:sha-?(?:1|224|256|384|512)|md5|blake2[bs]?|digest|checksum|hash|etag)"""
    r"""(?:[_-][\w-]*)?)(?P<sep>["']?\s*[:=]\s*["']?)(?P<hex>[A-Fa-f0-9]+)(?![\w])""",
    re.IGNORECASE)
_SECRET_LABEL_RE = re.compile(r"pass|secret|token|key|auth|cred|salt|session|cookie|sign", re.IGNORECASE)
# `sha256sum` output: the digest, one or two spaces (a `*` marks binary mode), then the file name.
_SUM_LINE_RE = re.compile(r"^(?P<hex>[A-Fa-f0-9]+)(?P<rest> [ *]\S.*)$", re.MULTILINE)


def _labelled_digest(match):
    if len(match.group("hex")) not in _DIGEST_LENGTHS or _SECRET_LABEL_RE.search(match.group("label")):
        return match.group(0)
    return match.group("label") + match.group("sep") + "public-digest"


def _sum_line(match):
    if len(match.group("hex")) not in _DIGEST_LENGTHS:
        return match.group(0)
    return "public-digest" + match.group("rest")


# A regular expression's character class with its brackets split off: `a-zA-Z0-9_/.`, `A-Fa-f0-9`. Seen in a
# benchmark run: a script that counted URLs in a page held /(?<![a-zA-Z0-9_/.])\/[\/][a-z]/g, and the run ended
# "a credential is written in clear text". Two or more ranges, each from a letter or digit to a later one of the same
# kind, with only class punctuation between them.
_CLASS_RANGE_RE = re.compile(r"[a-z]-[a-z]|[A-Z]-[A-Z]|[0-9]-[0-9]")
_CHAR_CLASS_RE = re.compile(r"(?:[a-z]-[a-z]|[A-Z]-[A-Z]|[0-9]-[0-9]|\\[wdsWDS]|[_./+=:@\\-])+")


def _char_class(token: str) -> bool:
    ranges = _CLASS_RANGE_RE.findall(token)
    return (bool(_CHAR_CLASS_RE.fullmatch(token)) and len(ranges) >= 2
            and all(r[0] <= r[2] for r in ranges))


# A folder path written with forward slashes, cut where a folder name has a space: `Labs/agent8088_prs/bench_runs/
# full_step2_20261123/sandbox/` from "E:/Palindrome Labs/...". Seen in a benchmark run, flagged as a credential. Every
# part is a readable name: words with at most two capitals and numbers, joined by `_`, `-` or `.`, a number only at
# the end of a word (agent8088, step2). The parts of a base64 key are a mix of capitals, small letters and digits.
_READABLE_PART_RE = re.compile(r"(?:[A-Za-z]+[0-9]*|[0-9]+)(?:[_.-](?:[A-Za-z]+[0-9]*|[0-9]+))*")


def _readable_path(token: str) -> bool:
    parts = [part for part in token.split("/") if part]
    return (token.count("/") >= 2 and len(parts) >= 2
            and all(_READABLE_PART_RE.fullmatch(part) and sum(c.isupper() for c in part) <= 2 for part in parts))


def _is_noise(token: str) -> bool:
    if _URL_RE.search(token) or _INTEGRITY_RE.fullmatch(token):
        return True
    if _char_class(token) or _readable_path(token):
        return True
    if _wordlike(token) or _codelike(token) or _identifier_like(token):
        return True
    if _PATHY_RE.search(token):
        return True
    if _PRODUCT_VERSION_RE.fullmatch(token):
        return True
    if token.lower() in _HASHISH_WORDS:
        return True
    # A dotted word is a filename or a package, not a credential.
    if token.count(".") == 1 and " " not in token and token.split(".")[0].isalpha():
        return True
    return False


def find_secrets(text: str) -> list:
    """Credential-shaped strings in ``text``. Empty list when there are none."""
    if not text or not text.strip():
        return []
    found = []
    seen = set()

    for pattern, label in _COMPILED:
        for match in pattern.finditer(text):
            value = match.group(0)
            if value in seen:
                continue
            seen.add(value)
            found.append(Finding(label, mask(value)))

    # The opaque-string pass judges what is left once URLs are taken out: a percent-encoded address would
    # otherwise be cut at every "%" into pieces that no longer look like part of a URL.
    # Keep encoded credentials intact outside URLs. Decode URL escapes instead
    # of deleting them: a font separator becomes '|', while an encoded key is
    # reassembled rather than broken into short, undetectable pieces.
    opaque_text = _URL_TEXT_RE.sub(" ", text)
    opaque_text = _WINDOWS_QUOTED_PATH_RE.sub(_mask_windows_path, opaque_text)
    opaque_text = _WINDOWS_PATH_RE.sub(_mask_windows_path, opaque_text)
    opaque_text = _RELATIVE_URL_RE.sub(lambda m: unquote(m.group(0)), opaque_text)
    # Only URL query context excuses version hashes; a standalone v=<hex>
    # assignment remains eligible for the credential detector.
    opaque_text = _LINK_VERSION_RE.sub(lambda m: m.group('prefix') + 'public-version', opaque_text)
    # Build manifests, lockfiles and checksum lists name their digests; a correct build was reported as
    # leaking a credential over the SHA-256 in its own manifest.
    opaque_text = _DIGEST_LABEL_RE.sub(_labelled_digest, opaque_text)
    opaque_text = _SUM_LINE_RE.sub(_sum_line, opaque_text)

    def user_agent(match):
        value = match.group('quoted') or match.group('plain') or ''
        def product(item):
            name = item.group('name')
            # Admit readable product names with one short number (agent8088,
            # Pokedex2Tool), never arbitrary mixed-case key/version strings.
            readable = (_identifier_like(name) or _wordlike(re.sub(r'\d+', '', name)))
            if readable and len(re.findall(r'\d+', name)) <= 1 and sum(c.isdigit() for c in name) <= 4:
                return 'public-product'
            return item.group(0)
        return match.group(0).replace(value, _UA_PRODUCT_RE.sub(product, value), 1) if value else match.group(0)

    opaque_text = _USER_AGENT_RE.sub(user_agent, opaque_text)
    for raw in _TOKEN_SPLIT_RE.split(opaque_text):
        token = _assigned_value(raw.strip(_EDGE_PUNCT))
        if len(token) < _MIN_MIXED or token in seen or _is_noise(token):
            continue
        if looks_like_opaque_credential(token):
            seen.add(token)
            found.append(Finding(OPAQUE_KIND, mask(token), weak=not re.search(r"[0-9]", token)))
    return found


# Files big enough to be generated data rather than hand-written source.
_MAX_SCAN_BYTES = 2 * 1024 * 1024
_SKIP_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".bz2", ".xz", ".tar", ".7z", ".woff", ".woff2", ".ttf", ".eot", ".mp4",
    ".mp3", ".wav", ".so", ".dll", ".dylib", ".exe", ".pyc", ".class", ".jar",
    ".wasm", ".bin", ".db", ".sqlite", ".sqlite3", ".parquet", ".arrow",
})


def scan_files(paths, *, scanned: set[str] | None = None) -> list:
    """Findings in written files; optionally report paths actually read.

    A skipped or unreadable file is not evidence that its contents are clean.
    Callers can use ``scanned`` to retire only successfully inspected files.
    """
    hits = []
    for path in paths:
        try:
            p = Path(path)
            if not p.is_file() or p.suffix.lower() in _SKIP_SUFFIXES:
                continue
            if p.stat().st_size > _MAX_SCAN_BYTES:
                continue
            content = p.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError, ValueError):
            # Unreadable, binary, or a dangling path. A scan that raises
            # would take the run down over a file it cannot open.
            continue
        if scanned is not None:
            scanned.add(str(p))
        for number, line in enumerate(content.splitlines(), 1):
            for finding in find_secrets(line):
                hits.append((str(p), number, finding))
    return hits


def describe(findings) -> str:
    """One line naming the shapes found. Never quotes a secret."""
    kinds = []
    for finding in findings:
        if finding.kind not in kinds:
            kinds.append(finding.kind)
    return ", ".join(kinds)


def warning(findings, where: str = "") -> str:
    """A user-facing warning. Names shapes and masked values, never secrets."""
    if not findings:
        return ""
    shown = ", ".join(f.masked for f in findings[:3])
    more = f" (+{len(findings) - 3} more)" if len(findings) > 3 else ""
    prefix = f"{where}: " if where else ""
    return (f"{prefix}this looks like it contains a credential "
            f"({describe(findings)}): {shown}{more}. "
            f"It is now in this session's history and on the model's context. "
            f"If it is a live key, revoke and reissue it.")
