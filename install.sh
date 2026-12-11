#!/bin/bash
# ============================================================================
# Agent8088 Installer — Linux, macOS, WSL2, Termux
# ============================================================================
# Usage:
#   curl -fsSL --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.sh | bash
#
# Installs agent8088 as an isolated uv tool with a global `agent8088` command.
# Handles: uv bootstrap, Python provisioning, git install, repo clone, venv,
# editable install, PATH/shim, config drop, and a setup wizard.
# ============================================================================

# ----------------------------------------------------------------------------
# CRLF guard -- must be the very first executable code, and must stay one line
# ----------------------------------------------------------------------------
# A checkout made on Windows with core.autocrlf=true and then run under WSL or Git
# Bash gives every line a trailing CR. bash reports that as `$'\r': command not
# found`, or a syntax error, on a line that looks perfectly fine -- which sends
# people hunting the wrong bug entirely.
#
# This is written as a single pipeline-and-list of simple commands, on purpose and
# tested: under CRLF, bash still executes simple commands (the stray CR just ends
# up inside an argument) but fails to parse ANY compound keyword. `case ... in` and
# both forms of `if ... then ... fi` die with a syntax error before running, so a
# guard written with either can never fire on the file it is meant to diagnose.
# Keep this on one line, before everything else, and do not "tidy" it into an if.
#
# .gitattributes (install.sh text eol=lf) is the actual prevention; this is the
# diagnostic for a checkout that predates it. `exit 1` picks up the stray CR and
# so exits 255 with a "numeric argument required" note -- cosmetic, still non-zero.
#
# Strict POSIX, like the preflight below: `curl | sh` on Debian runs this under
# dash, and a ${BASH_SOURCE[0]} here made dash print "Bad substitution" before the
# friendly "needs bash" message could. "$0" is the script path whenever there is
# a file to check (bash install.sh, sh install.sh). Piped, it is "bash"/"sh" or
# the shell binary's own path (`curl | /bin/sh`), so only a first line that is a
# "#!" line counts -- a binary never starts with one, and a piped download is LF.
head -n 1 "$0" 2>/dev/null | grep -q "^#!.*$(printf '\r')" && printf '%s\n' "ERROR: this file has Windows (CRLF) line endings." "  Fix:  perl -pi -e 's/\r\$//' \"$0\"" "  Or:   curl -fsSL --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.sh | bash   (use LF line endings)" >&2 && exit 1

# ----------------------------------------------------------------------------
# Shell preflight -- must be the first executable code in this file
# ----------------------------------------------------------------------------
# This script uses bash arrays in ~30 places. Under dash, busybox ash or zsh those
# are either a syntax error or silently wrong (zsh arrays are 1-indexed), and the
# failure surfaces hundreds of lines later as something apparently unrelated. The
# documented invocation is `curl -fsSL <url> | bash`, but `| sh` is the reflex, so
# re-exec under bash rather than refusing -- and only refuse when there is no bash
# at all.
#
# Written in strict POSIX sh, because it has to parse before we know what shell is
# running it. Nothing above this point may use a bash-only construct.
if [ -z "${BASH_VERSION:-}" ]; then
    if command -v bash >/dev/null 2>&1; then
        # When piped, $0 is "sh"/"bash" rather than a path, so re-execing $0 cannot
        # work and there is no file to hand to bash either -- print the fix instead.
        # `curl | /bin/sh` makes $0 the sh binary itself, which IS a file; only
        # re-exec something whose first line is a bash shebang (this script).
        if [ -f "$0" ] && head -n 1 "$0" 2>/dev/null | grep -q '^#!.*bash'; then exec bash "$0" "$@"; fi
        echo "This installer needs bash. Re-run it as:" >&2
        echo "  curl -fsSL --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.sh | bash" >&2
        exit 1
    fi
    echo "ERROR: bash is required and was not found." >&2
    echo "  Alpine / busybox:  apk add bash" >&2
    echo "  Then:              curl -fsSL --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.sh | bash" >&2
    exit 1
fi

# bash 3.2 is the floor: stock macOS ships 3.2.57 and will never be upgraded, so
# this script is written to that level (no associative arrays, no ${x,,}, no
# mapfile). scripts/check_installer_portability.sh keeps it that way. Anything
# older than 3.1 predates `+=(` on arrays.
case "${BASH_VERSINFO[0]:-0}" in
    0|1|2) echo "ERROR: bash ${BASH_VERSION:-?} is too old; bash 3.2+ required." >&2; exit 1 ;;
esac

set -e

# Guard against environment leakage when launched from another tool session.
if [ -n "${PYTHONPATH:-}" ]; then
    echo "⚠ Ignoring inherited PYTHONPATH during install to avoid module shadowing"
    unset PYTHONPATH
fi
if [ -n "${PYTHONHOME:-}" ]; then
    echo "⚠ Ignoring inherited PYTHONHOME during install"
    unset PYTHONHOME
fi

# Prevent uv from discovering config files from the wrong user's home dir.
export UV_NO_CONFIG=1

# ----------------------------------------------------------------------------
# Tool-level stall guards
# ----------------------------------------------------------------------------
# The wall-clock wrappers below are a backstop, not the first line of defence.
# Without these, a registry that accepts the connection and then goes quiet burns
# the ENTIRE wall-clock budget inside one dead request, so the wrapper's kill is
# the first thing that happens rather than a fast failure and a retry against a
# mirror that works. Each tool has its own stall detector; turn them all on.
#
# Only set when unset, so an operator on a genuinely slow link can raise them.
export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-60}"
export PIP_DEFAULT_TIMEOUT="${PIP_DEFAULT_TIMEOUT:-60}"
export PIP_RETRIES="${PIP_RETRIES:-3}"

# git aborts a transfer that stays under 1 KB/s for 60s. This is what bounds the
# byte-moving part of `git clone` / `git fetch`; run_with_timeout around them
# bounds the local object-write phase, which these two variables do not cover.
export GIT_HTTP_LOW_SPEED_LIMIT="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"
export GIT_HTTP_LOW_SPEED_TIME="${GIT_HTTP_LOW_SPEED_TIME:-60}"

# Curl flags for every download: give up on a dead TCP handshake, and abort a
# transfer crawling under 1 KB/s for 30s. An array, not a space-separated string:
# an unquoted string only word-splits in shells that do that, so the string form
# silently degrades to one giant argument ("option --connect-timeout 20 ...: is
# unknown") anywhere it is reused outside bash. The array is also SC2086-clean.
CURL_STALL_FLAGS=(--connect-timeout 20 --speed-limit 1024 --speed-time 30)

# Download one URL to one path, trying curl first and falling back to wget. Some
# minimal base images (notably a few Alpine variants used in CI containers) ship
# wget but not curl, or vice versa -- Aider's installer documents the same
# curl-then-wget fallback for exactly this reason. Returns the underlying tool's
# exit code; the caller already treats a non-zero/timeout result as "this optional
# stage didn't work" rather than a hard failure.
_download_file() {
    local _dl_url="$1" _dl_out="$2" _dl_timeout="$3"
    if command -v curl >/dev/null 2>&1; then
        # --proto '=https' --tlsv1.2: refuse anything but https + TLS1.2+, so a
        # compromised/misconfigured DNS or redirect can't quietly downgrade this
        # to a plaintext or legacy-TLS transfer. This matters here specifically
        # because the one call site extracts and then EXECUTES the downloaded
        # archive (a Node.js runtime, then npm installs from it) with no
        # checksum verification of its own.
        run_with_timeout "$_dl_timeout" curl -fsSL --proto '=https' --tlsv1.2 \
            "${CURL_STALL_FLAGS[@]}" "$_dl_url" -o "$_dl_out" 2>/dev/null
        return $?
    fi
    if command -v wget >/dev/null 2>&1; then
        # wget's nearest equivalents: --timeout bounds a stalled read (curl's
        # --speed-time), --tries=1 avoids wget's own silent retry loop stacking on
        # top of run_with_timeout's wall clock. --https-only is wget's closest
        # match to curl's --proto/--tlsv1.2 pin above: it refuses a plain-http
        # URL or a redirect down to one.
        run_with_timeout "$_dl_timeout" wget -q --https-only --timeout=30 --tries=1 -O "$_dl_out" "$_dl_url" 2>/dev/null
        return $?
    fi
    log_warn "Neither curl nor wget is available - cannot download $_dl_url"
    return 1
}

# ----------------------------------------------------------------------------
# Proxy
# ----------------------------------------------------------------------------
# curl, uv, pip and git all read HTTP_PROXY / HTTPS_PROXY / NO_PROXY already, so
# the work here is normalisation rather than plumbing: curl prefers the lowercase
# spelling and Python's requests prefers the uppercase one, so a proxy exported in
# only one case silently applies to only some of the tools -- which looks like
# "the installer works up to the Python step".
for _pv in http_proxy https_proxy no_proxy; do
    # tr, not ${_pv^^}: uppercasing expansions needs bash 4 and macOS ships 3.2.
    _pv_upper="$(printf '%s' "$_pv" | tr 'a-z' 'A-Z')"
    eval "_pv_lower_val=\${$_pv:-}"
    eval "_pv_upper_val=\${$_pv_upper:-}"
    if [ -n "$_pv_lower_val" ] && [ -z "$_pv_upper_val" ]; then
        export "$_pv_upper=$_pv_lower_val"
    elif [ -n "$_pv_upper_val" ] && [ -z "$_pv_lower_val" ]; then
        export "$_pv=$_pv_upper_val"
    fi
done
unset _pv _pv_upper _pv_lower_val _pv_upper_val
if [ -n "${HTTPS_PROXY:-}" ]; then
    # ##*@ strips any credentials: HTTPS_PROXY frequently carries
    # user:password@host, and echoing it would put a secret in the terminal
    # scrollback and in any CI log that captures this run.
    echo "Using proxy: ${HTTPS_PROXY##*@}"
fi

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
REPO_URL="https://github.com/palindrome-rl/AGENT8088.git"
REPO_BRANCH="${AGENT8088_BRANCH:-AGENT8088-v1.4}"
AGENT8088_HOME="${AGENT8088_HOME:-$HOME/.agent8088}"
INSTALL_DIR="$AGENT8088_HOME/agent8088"
PYTHON_VERSION="3.11"
PYTHON_FALLBACK_VERSIONS=("3.12" "3.10")
NODE_VERSION="22.11.0"
INSTALLER_URL="https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.sh"
# Everything the heavy stages print goes here instead of /dev/null, so a failure
# can show its last lines and the user has a file to attach to a bug report.
INSTALL_LOG="$AGENT8088_HOME/install.log"
# mkdir is atomic, so a directory is the lock: two installers at once would
# race on the same clone, venv and node_modules and corrupt all three.
INSTALL_LOCK_DIR="$AGENT8088_HOME/.install.lock"
# Name of the stage main() is in, for the "Install stopped during ..." message.
STAGE=""

# Options
SKIP_SETUP=false
BRANCH="$REPO_BRANCH"
# Empty until --memory, $AGENT8088_INSTALL_MEM0 or the prompt resolves it.
MEMORY_CHOICE=""
MEMORY_ENGINE=""
# Empty (unset) until --with/--skip-libreoffice or $AGENT8088_INSTALL_LIBREOFFICE
# resolves it; true/false once decided.
LIBREOFFICE_CHOICE=""
# Empty until --with/--skip-ollama, $AGENT8088_INSTALL_OLLAMA or the prompt resolves it.
OLLAMA_CHOICE=""
# Semantic recall after the embedding stage: on, off, or empty before it runs.
SEMANTIC_RECALL=""
IS_INTERACTIVE=true
FRESH_INSTALL=false
CONFIG_CREATED=false
INITIAL_SETUP_RAN=false
# Readiness flags set by the new stages so verify_install can report actual state.
GATEWAY_EXTRAS_INSTALLED=false
SEARCH_EXTRAS_INSTALLED=false
CHROMIUM_INSTALLED=false
OCR_INSTALLED=false
REVIEW_INSTALLED=false
REVIEW_EXECUTABLE=""
# Pinned: the delegation JSON contract is version-specific.
OPEN_CODE_REVIEW_VERSION="1.12.1"
MEM0_INSTALLED=false
LIBREOFFICE_INSTALLED=false
REPOSITORY_INSTALLED=false
NODE_INSTALLED=false
WHATSAPP_BRIDGE_READY=false
SANDBOX_INSTALLED=false

# Detect non-interactive mode (curl | bash). When stdin is not a terminal,
# read -p fails with EOF, causing set -e to abort.
if [ -t 0 ]; then
    IS_INTERACTIVE=true
else
    IS_INTERACTIVE=false
fi

# An option that takes a value must get one. `--branch` as the last argument
# used to hit `shift 2` with one word left, which fails under set -e with no
# message at all; `--branch --skip-setup` silently installed a branch named
# "--skip-setup".
_require_option_value() {
    if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "ERROR: $1 needs a value, e.g. $1 $3" >&2
        exit 1
    fi
    case "$2" in
        -*) echo "ERROR: $1 needs a value, got the option '$2'. Example: $1 $3" >&2; exit 1 ;;
    esac
}

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --skip-setup) SKIP_SETUP=true; shift ;;
        --branch)
            _require_option_value "$1" "${2:-}" "AGENT8088-v1.4"
            BRANCH="$2"; shift 2 ;;
        --memory)
            _require_option_value "$1" "${2:-}" "native"
            case "$2" in
                native|mem0) MEMORY_CHOICE="$2" ;;
                *) echo "Unknown memory backend: $2 (expected native or mem0)"; exit 1 ;;
            esac
            shift 2
            ;;
        --with-libreoffice) LIBREOFFICE_CHOICE=true; shift ;;
        --skip-libreoffice) LIBREOFFICE_CHOICE=false; shift ;;
        --with-ollama) OLLAMA_CHOICE=true; shift ;;
        --skip-ollama) OLLAMA_CHOICE=false; shift ;;
        -h|--help)
            echo "Agent8088 Installer"
            echo ""
            echo "Usage: curl -fsSL --proto '=https' --tlsv1.2 $INSTALLER_URL | bash -s -- [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --skip-setup          Skip interactive setup wizard"
            echo "  --branch NAME         Git branch to install (default: $REPO_BRANCH)"
            echo "  --memory BACKEND      Memory engine: native (default) or mem0"
            echo "  --with-libreoffice    Also install LibreOffice (off by default; docx/pptx/xlsx conversion)"
            echo "  --skip-libreoffice    Don't install LibreOffice (the default)"
            echo "  --with-ollama         Install Ollama if missing, for semantic memory recall (asked otherwise)"
            echo "  --skip-ollama         Don't install Ollama (an installed one is still started)"
            echo "  -h, --help            Show this help"
            exit 0
            ;;
        *) echo "Unknown option: $1 (see --help)"; exit 1 ;;
    esac
done

# The exact command to re-run, for every "re-run the installer" message.
if [ "$BRANCH" = "AGENT8088-v1.4" ]; then
    INSTALL_CMD="curl -fsSL --proto '=https' --tlsv1.2 $INSTALLER_URL | bash"
else
    INSTALL_CMD="curl -fsSL --proto '=https' --tlsv1.2 $INSTALLER_URL | AGENT8088_BRANCH=$BRANCH bash"
fi

# ----------------------------------------------------------------------------
# Helper functions
# ----------------------------------------------------------------------------
log_info()    { echo -e "\033[0;36m→\033[0m $1"; }
log_success() { echo -e "\033[0;32m✓\033[0m $1"; }
log_warn()    { echo -e "\033[0;33m⚠\033[0m $1"; }
log_error()   { echo -e "\033[0;31m✗\033[0m $1"; }

# Whether a question can reach a human at all. IS_INTERACTIVE covers the
# `bash install.sh` case; the documented install method is `curl -fsSL <url> |
# bash`, which makes stdin the pipe (IS_INTERACTIVE=false) even though a real
# terminal is sitting right there as /dev/tty -- the same trick prompt_yes_no
# already uses. Without this, every prompt below silently defaults on the one
# install path the README tells people to use.
_can_prompt() {
    [ "$IS_INTERACTIVE" = true ] && return 0
    [ -r /dev/tty ] && [ -w /dev/tty ]
}

# Print a prompt to the real terminal and read one line of the answer back
# from it, working whether stdin is a tty (direct install) or a pipe (curl |
# bash, where /dev/tty is still the terminal). Echoes the raw answer.
_read_from_terminal() {
    local prompt="$1" answer=""
    if [ "$IS_INTERACTIVE" = true ]; then
        printf "%s" "$prompt" >&2
        read -r answer || answer=""
    else
        printf "%s" "$prompt" > /dev/tty
        IFS= read -r answer < /dev/tty || answer=""
    fi
    echo "$answer"
}

# Which memory engine to install: echoes "native" or "mem0".
#
# native needs nothing beyond the core install (SQLite plus the embedder). mem0
# pulls mem0ai, qdrant-client, grpcio, sqlalchemy and the ollama client, and
# reuses the embedding model the install already pulls for native memory, so it
# is opt-in. The non-interactive default is
# native for the same reason every other heavy optional stage skips unattended:
# a piped `curl | bash` must not spend minutes on something nobody asked for.
resolve_memory_choice() {
    if [ -n "$MEMORY_CHOICE" ]; then
        echo "$MEMORY_CHOICE"
        return
    fi
    case "${AGENT8088_INSTALL_MEM0:-}" in
        1|y|yes|true|mem0)    echo "mem0"; return ;;
        0|n|no|false|native)  echo "native"; return ;;
    esac
    if ! _can_prompt || [ -n "${CI:-}" ]; then
        echo "native"
        return
    fi
    # Prompt on the terminal, not stdout: this function's stdout is the answer.
    {
        echo ""
        echo "    Agent8088 remembers facts across sessions. Pick the backend:"
        echo "      native - SQLite with keyword + semantic search. No extra downloads."
        echo "      mem0   - Mem0 with a Qdrant vector store and LLM fact extraction."
        echo "               Adds ~200 MB of dependencies plus an embedding model."
        echo "    Either can be changed later with /memory engine <name>."
    } >&2
    local answer=""
    while [ "$answer" != "native" ] && [ "$answer" != "mem0" ]; do
        answer="$(_read_from_terminal "Which memory backend? [native/mem0]: ")"
        [ -z "$answer" ] && { echo "native"; return; }
        answer="$(echo "$answer" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    done
    echo "$answer"
}

# Whether to install LibreOffice: echoes "true" or "false".
#
# Gives .docx/.pptx/.xlsx to PDF conversion, legacy .doc/.ppt/.xls reading, and
# Excel formula recalculation (see documents.py's _soffice_executable). It is
# the slowest optional stage here by a wide margin, so it is opt-in only:
# --with-libreoffice or AGENT8088_INSTALL_LIBREOFFICE=1, or later
# `agent8088 --libreoffice-setup`. Same contract as install.ps1.
resolve_libreoffice_choice() {
    if [ -n "$LIBREOFFICE_CHOICE" ]; then
        echo "$LIBREOFFICE_CHOICE"
        return
    fi
    case "${AGENT8088_INSTALL_LIBREOFFICE:-}" in
        1|y|yes|true)  echo "true"; return ;;
    esac
    echo "false"
}

# Best-effort install: macOS via Homebrew cask, Linux via the distro's package
# manager (apt/dnf/pacman); anything else falls through to record_skip below.
# Non-fatal at every branch -- LibreOffice-backed conversion degrades to a
# clear "not available" at runtime (documents.py), so a failed or unsupported
# install must not fail the whole installer.
install_libreoffice() {
    if command -v soffice >/dev/null 2>&1; then
        log_success "LibreOffice already installed"
        LIBREOFFICE_INSTALLED=true
        return
    fi
    log_info "Installing LibreOffice; this can take several minutes..."
    local _rc=0
    case "$OS" in
        macos)
            if command -v brew >/dev/null 2>&1; then
                run_with_timeout "$T_LIBREOFFICE" brew install --cask libreoffice \
                    >/dev/null 2>&1 || _rc=$?
            else
                _rc=1
            fi
            ;;
        linux)
            local sudo_cmd=""
            [ "$(id -u 2>/dev/null || echo 1000)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo_cmd="sudo"
            case "$DISTRO" in
                ubuntu|debian)
                    _apt_install "$T_LIBREOFFICE" libreoffice || _rc=$?
                    ;;
                fedora)
                    run_with_timeout "$T_LIBREOFFICE" $sudo_cmd dnf install -y libreoffice \
                        >/dev/null 2>&1 || _rc=$?
                    ;;
                arch)
                    run_with_timeout "$T_LIBREOFFICE" $sudo_cmd pacman -S --noconfirm libreoffice-fresh \
                        >/dev/null 2>&1 || _rc=$?
                    ;;
                *) _rc=1 ;;
            esac
            ;;
        *) _rc=1 ;;
    esac
    if [ "$_rc" -eq 0 ] && command -v soffice >/dev/null 2>&1; then
        LIBREOFFICE_INSTALLED=true
        log_success "LibreOffice installed"
        return
    fi
    if [ "$_rc" -eq 124 ]; then
        warn_stage 124 "$T_LIBREOFFICE" "LibreOffice" \
            ".docx/.pptx/.xlsx conversion will be unavailable" \
            "install LibreOffice manually from https://www.libreoffice.org/download/"
    else
        log_warn "LibreOffice install did not complete."
        record_skip "LibreOffice" "install failed or no supported package manager found" \
            "install LibreOffice manually from https://www.libreoffice.org/download/"
    fi
}

# Rewrite an existing memory_engine line rather than appending, so rerunning the
# installer cannot stack duplicates for the config parser to resolve.
set_configured_memory_engine() {
    local config_file="$1" engine="$2"
    [ -f "$config_file" ] || return 1
    if grep -q '^[[:space:]]*memory_engine[[:space:]]*=' "$config_file"; then
        # -i differs between GNU and BSD sed, so write a temp file and move it.
        sed "s|^[[:space:]]*memory_engine[[:space:]]*=.*|memory_engine=$engine|" \
            "$config_file" > "$config_file.tmp" && mv "$config_file.tmp" "$config_file"
    else
        echo "memory_engine=$engine" >> "$config_file"
    fi
}

set_configured_code_review() {
    local config_file="$1" executable="$2" tmp_file="${1}.review.$$"
    [ -f "$config_file" ] || return 1
    local saw_enabled=false saw_executable=false line trimmed
    : > "$tmp_file" || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            open_code_review_enabled=*)
                printf '%s\n' 'open_code_review_enabled=1' >> "$tmp_file"; saw_enabled=true ;;
            open_code_review_executable=*)
                printf 'open_code_review_executable=%s\n' "$executable" >> "$tmp_file"; saw_executable=true ;;
            *) printf '%s\n' "$line" >> "$tmp_file" ;;
        esac
    done < "$config_file"
    [ "$saw_enabled" = true ] || printf '%s\n' 'open_code_review_enabled=1' >> "$tmp_file"
    [ "$saw_executable" = true ] || printf 'open_code_review_executable=%s\n' "$executable" >> "$tmp_file"
    mv "$tmp_file" "$config_file"
}

# ----------------------------------------------------------------------------
# Timeouts for the network stages
# ----------------------------------------------------------------------------
# Every optional stage already tolerated a *failure* (`|| true` + log_warn), but
# nothing protected any stage from a *hang*. A stalled `ollama pull`, an npm
# registry that accepts the connection and then goes quiet, a wedged Ollama
# daemon, or a package download that dribbles bytes forever left the installer
# waiting indefinitely with no way out but Ctrl-C.
#
# Limits are deliberately moderate rather than maximally generous: an optional
# stage degrades to a "run this to fix it later" message, so the cost of cutting
# a slow-but-working download short is one rerun, while the cost of waiting too
# long is an installer that looks frozen. Sized so a ~4 Mbps link finishes
# comfortably.
#
# Scale them all for a slow connection:
#   curl -fsSL <url> | AGENT8088_TIMEOUT_SCALE=3 bash
TIMEOUT_SCALE="${AGENT8088_TIMEOUT_SCALE:-1}"
case "$TIMEOUT_SCALE" in
    ''|*[!0-9]*) TIMEOUT_SCALE=1 ;;
esac
[ "$TIMEOUT_SCALE" -lt 1 ] && TIMEOUT_SCALE=1

T_OLLAMA_CHECK=$((15  * TIMEOUT_SCALE))   # nothing, local - instant unless the daemon is wedged
T_OLLAMA_PULL=$((600  * TIMEOUT_SCALE))   # 274 MB embedding model
T_OLLAMA_INSTALL=$((1200 * TIMEOUT_SCALE)) # ~1 GB Ollama download, opt-in
T_NPM=$((300          * TIMEOUT_SCALE))   # 142 small packages, mostly round-trips
T_CHROMIUM=$((600     * TIMEOUT_SCALE))   # ~150 MB browser download
T_NODE_DL=$((180      * TIMEOUT_SCALE))   # ~30 MB tarball
T_PIP=$((300          * TIMEOUT_SCALE))   # gateway extras: tens of MB of wheels
T_LIBREOFFICE=$((1800 * TIMEOUT_SCALE))   # ~350 MB+ plus dependency resolution/install
T_GIT=$((600          * TIMEOUT_SCALE))   # shallow clone: small, but a stalled fetch hangs
# The core editable install is the stage that actually hangs: it pulls
# playwright's and ddgs's native wheels plus mcp and Pillow. Not optional, so a
# premature cut fails the install outright -- but it is still the largest
# download set here, so it gets the same 10m ceiling as Chromium rather than a
# looser one. AGENT8088_TIMEOUT_SCALE raises it for a genuinely slow link.
T_CORE_INSTALL=$((600 * TIMEOUT_SCALE))
T_OCR_MODELS=$((600   * TIMEOUT_SCALE))   # OCR detection + recognition models
T_VENV=$((300         * TIMEOUT_SCALE))   # uv may download a CPython build
T_UV_BOOT=$((300      * TIMEOUT_SCALE))   # uv self-installer

# Does this `timeout` understand -k (kill-after)? GNU coreutils >= 7 and busybox
# >= 1.30 do; older busybox treats -k as the command name and would run the
# wrong thing entirely. Probed once, because getting it wrong is silent.
_TIMEOUT_HAS_K=""
# pid of a command the watchdog fallback below runs in the background, so the
# INT/TERM trap can stop it (a background job in a script ignores SIGINT).
_RWT_CHILD_PID=""
_timeout_supports_k() {
    if [ -z "$_TIMEOUT_HAS_K" ]; then
        if timeout -k 1 1 true >/dev/null 2>&1; then _TIMEOUT_HAS_K=yes
        else _TIMEOUT_HAS_K=no
        fi
    fi
    [ "$_TIMEOUT_HAS_K" = yes ]
}

# Run a command under a wall-clock limit. macOS ships no `timeout` (it is GNU
# coreutils), so prefer timeout/gtimeout where they exist and fall back to a
# background watchdog that escalates TERM -> KILL.
#
# -k 10 matters: plain SIGTERM loses to a child that traps or ignores it (npm's
# node wrapper does), so the child survives its own timeout and the installer
# hangs anyway -- the "the timeout does not work" symptom.
#
# Returns 124 on timeout, matching GNU timeout, so callers can tell a hang from
# an ordinary failure. A SIGKILLed child surfaces as 137 and a SIGTERMed one as
# 143, so both are normalized to 124 -- warn_stage only recognizes 124 as a hang.
# Must not let `wait` trip `set -e`.
run_with_timeout() {
    local _secs="$1"; shift
    local _rc=0

    if command -v timeout >/dev/null 2>&1; then
        if _timeout_supports_k; then
            timeout -k 10 "$_secs" "$@" || _rc=$?
        else
            timeout "$_secs" "$@" || _rc=$?
        fi
        case "$_rc" in 137|143) _rc=124 ;; esac
        return $_rc
    fi
    if command -v gtimeout >/dev/null 2>&1; then
        gtimeout -k 10 "$_secs" "$@" || _rc=$?
        case "$_rc" in 137|143) _rc=124 ;; esac
        return $_rc
    fi

    "$@" &
    local _pid=$!
    _RWT_CHILD_PID=$_pid
    (
        _waited=0
        while [ "$_waited" -lt "$_secs" ]; do
            kill -0 "$_pid" 2>/dev/null || exit 0
            sleep 1
            _waited=$((_waited + 1))
        done
        kill -TERM "$_pid" 2>/dev/null || true
        sleep 10
        kill -KILL "$_pid" 2>/dev/null || true
    ) >/dev/null 2>&1 &
    local _watchdog=$!

    wait "$_pid" 2>/dev/null || _rc=$?
    _RWT_CHILD_PID=""
    kill -KILL "$_watchdog" 2>/dev/null || true
    wait "$_watchdog" 2>/dev/null || true

    case "$_rc" in 137|143) _rc=124 ;; esac
    return $_rc
}

# Like run_with_timeout, but for a command that needs to read the password
# from the controlling terminal (currently just `sudo -v`).
#
# Plain `timeout` puts its child in a new process group -- that's exactly
# what lets -k 10 kill an entire misbehaving subtree, but it also means a
# child that tries to read /dev/tty is no longer in the terminal's foreground
# process group. The kernel responds to that with SIGTTIN, whose default
# action is to STOP the process. Nothing here ever does `fg`/SIGCONT, so it
# stays stopped until this same function's own -k 10 eventually SIGKILLs it --
# up to T_PIP+10s (minutes) after a perfectly correct password was typed,
# with the keystrokes themselves just echoing into the tty unconsumed. That
# reproduced 100% of the time in a Docker+tmux harness before this existed.
#
# --foreground keeps the child in the caller's own process group so it can
# actually read the prompt. Only used for `sudo -v`, which has no children of
# its own that could dodge a plain SIGTERM, so losing group-kill here has no
# downside.
run_with_timeout_foreground() {
    local _secs="$1"; shift
    local _rc=0

    if command -v timeout >/dev/null 2>&1; then
        if _timeout_supports_k; then
            timeout --foreground -k 10 "$_secs" "$@" || _rc=$?
        else
            timeout --foreground "$_secs" "$@" || _rc=$?
        fi
        case "$_rc" in 137|143) _rc=124 ;; esac
        return $_rc
    fi
    if command -v gtimeout >/dev/null 2>&1; then
        gtimeout --foreground -k 10 "$_secs" "$@" || _rc=$?
        case "$_rc" in 137|143) _rc=124 ;; esac
        return $_rc
    fi

    # No timeout/gtimeout binary: same manual watchdog as run_with_timeout.
    # `"$@" &` in a non-interactive script never creates a new process group
    # on its own, so this fallback was never affected by the SIGTTIN bug above.
    "$@" &
    local _pid=$!
    _RWT_CHILD_PID=$_pid
    (
        _waited=0
        while [ "$_waited" -lt "$_secs" ]; do
            kill -0 "$_pid" 2>/dev/null || exit 0
            sleep 1
            _waited=$((_waited + 1))
        done
        kill -TERM "$_pid" 2>/dev/null || true
        sleep 10
        kill -KILL "$_pid" 2>/dev/null || true
    ) >/dev/null 2>&1 &
    local _watchdog=$!

    wait "$_pid" 2>/dev/null || _rc=$?
    _RWT_CHILD_PID=""
    kill -KILL "$_watchdog" 2>/dev/null || true
    wait "$_watchdog" 2>/dev/null || true

    case "$_rc" in 137|143) _rc=124 ;; esac
    return $_rc
}

# Skipped-stage ledger, printed as one block at the end of the run.
#
# Warnings are emitted as each stage runs, which on a multi-minute install means
# they have scrolled well out of view by the time it finishes - the WhatsApp
# bridge failing was reported and still went unnoticed. Recording them lets the
# final summary state plainly what did not install and how to fix each one.
# Fields are tab-separated: label, reason, fix command.
SKIPPED_STAGES=()

# NOTE for future edits: this appends to a shell array, so it must be called at
# statement level. A call inside a pipeline or `( ... )` runs in a subshell, the
# append is discarded when that subshell exits, and the stage then vanishes from
# the final summary while still printing its warning -- a silent half-failure.
record_skip() {
    SKIPPED_STAGES+=("$1"$'\t'"$2"$'\t'"${3:-}")
}

# Warn about a stage that did not complete, naming a hang as a hang. "timed out
# after 10m" and "failed" point at different fixes. The optional 5th argument is
# the command that repairs it, surfaced again in the final summary.
warn_stage() {
    local _rc="$1" _secs="$2" _what="$3" _consequence="$4" _fix="${5:-}"
    local _reason
    if [ "$_rc" -eq 124 ]; then
        _reason="timed out after $((_secs / 60))m"
        log_warn "$_what timed out after $((_secs / 60))m - $_consequence"
        log_warn "On a slow connection, rerun the installer with AGENT8088_TIMEOUT_SCALE=3"
    else
        _reason="failed (exit $_rc)"
        log_warn "$_what failed - $_consequence"
    fi
    record_skip "$_what" "$_reason" "$_fix"
}

# Final block: what did not install, why, and the command that fixes it. Silent
# when everything succeeded.
print_skipped_summary() {
    [ "${#SKIPPED_STAGES[@]}" -eq 0 ] && return 0
    local _entry _label _reason _fix
    echo ""
    echo -e "\033[0;33m${#SKIPPED_STAGES[@]} optional component(s) did not install:\033[0m"
    for _entry in "${SKIPPED_STAGES[@]}"; do
        IFS=$'\t' read -r _label _reason _fix <<< "$_entry"
        echo -e "  \033[0;33m•\033[0m $_label — $_reason"
        [ -n "$_fix" ] && echo "      fix: $_fix"
    done
    echo ""
    echo "  The core agent is installed and works without these."
}

# JSON string body for $1 (no surrounding quotes). Pure bash, so it works
# before any Python exists, and one character at a time on purpose: bash 3.2
# (macOS /bin/bash) keeps quotes inside a ${var//pat/rep} replacement
# literally, so the substitution form corrupts the output there. Bash strings
# cannot hold NUL; non-ASCII text passes through unchanged, which JSON allows.
_json_escape() {
    local _s="$1" _out="" _c _i=0 _n=${#1} _code
    while [ "$_i" -lt "$_n" ]; do
        _c="${_s:_i:1}"
        case "$_c" in
            '"') _out+='\"' ;;
            '\') _out+='\\' ;;
            $'\n') _out+='\n' ;;
            $'\r') _out+='\r' ;;
            $'\t') _out+='\t' ;;
            [[:cntrl:]])
                printf -v _code '%d' "'$_c"
                printf -v _c '\\u%04x' "$_code"
                _out+="$_c" ;;
            *) _out+="$_c" ;;
        esac
        _i=$((_i + 1))
    done
    printf '%s' "$_out"
}

# Persist the skipped-stage ledger to $AGENT8088_HOME/install-state.json for
# the startup banner, /doctor and agent8088 --doctor. A stage fixed by a
# re-run drops out; written to a temp file and renamed, so a reader never sees
# half a file. Never fails the install.
write_install_state() {
    local _file="$AGENT8088_HOME/install-state.json"
    local _tmp="$_file.tmp.$$" _entry _label _reason _fix _sep="" _when
    _when="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "")"
    {
        printf '{"version": 1, "installed_at": "%s", "skipped": [' "$(_json_escape "$_when")"
        if [ "${#SKIPPED_STAGES[@]}" -gt 0 ]; then
            for _entry in "${SKIPPED_STAGES[@]}"; do
                # Split on the first two tabs by hand: `read` with IFS=tab
                # collapses an empty middle field and stops at a newline.
                _label="${_entry%%$'\t'*}"
                _entry="${_entry#*$'\t'}"
                _reason="${_entry%%$'\t'*}"
                _fix="${_entry#*$'\t'}"
                printf '%s\n  {"stage": "%s", "reason": "%s", "fix": "%s"}' "$_sep" \
                    "$(_json_escape "$_label")" "$(_json_escape "$_reason")" "$(_json_escape "$_fix")"
                _sep=","
            done
        fi
        printf '\n]}\n'
    } > "$_tmp" 2>/dev/null && mv -f "$_tmp" "$_file" 2>/dev/null || {
        rm -f "$_tmp" 2>/dev/null
        log_warn "Could not save the skipped-stage diagnostics to $_file"
    }
    return 0
}

# The install command with one more environment variable in front of bash, for
# messages: `_install_cmd_with UV_NATIVE_TLS=1` -> "curl ... | UV_NATIVE_TLS=1 bash".
_install_cmd_with() {
    echo "${INSTALL_CMD%bash}$1 bash"
}

# ----------------------------------------------------------------------------
# Who is running this
# ----------------------------------------------------------------------------
# `sudo curl ... | bash` (or `curl ... | sudo bash`) installs into root's home --
# or, where sudo keeps HOME, into the user's home as root-owned files the user
# can then neither update nor delete. The installer asks for sudo itself for the
# few system packages it needs, so refuse the sudo form outright. Plain root with
# no SUDO_USER (a container, a root-only VM) is a legitimate target: allow it.
check_invoking_user() {
    local _uid
    _uid="$(id -u 2>/dev/null || echo 1000)"
    [ "$_uid" -eq 0 ] || return 0
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && [ "${AGENT8088_ALLOW_SUDO:-}" != "1" ]; then
        log_error "Don't run the installer with sudo; it asks for sudo itself when needed."
        log_info "Under sudo it installs for root, not for $SUDO_USER, and leaves root-owned files behind."
        log_info "Re-run as $SUDO_USER, without sudo:"
        log_info "  $INSTALL_CMD"
        exit 1
    fi
    log_warn "Running as root: agent8088 will be installed for root, in $AGENT8088_HOME."
    log_info "That is right for a container or a root-only machine; otherwise re-run as your normal user."
}

# ----------------------------------------------------------------------------
# Single-instance lock
# ----------------------------------------------------------------------------
INSTALL_LOCK_HELD=false
acquire_install_lock() {
    if ! mkdir -p "$AGENT8088_HOME" 2>/dev/null; then
        log_error "Cannot create $AGENT8088_HOME"
        log_info "Check that $(dirname "$AGENT8088_HOME") is writable by $(id -un 2>/dev/null || echo you), or set AGENT8088_HOME."
        exit 1
    fi
    local _pid=""
    if ! mkdir "$INSTALL_LOCK_DIR" 2>/dev/null; then
        _pid="$(cat "$INSTALL_LOCK_DIR/pid" 2>/dev/null || true)"
        if [ -z "$_pid" ]; then
            # Another installer may be between its mkdir and writing its pid.
            sleep 1
            _pid="$(cat "$INSTALL_LOCK_DIR/pid" 2>/dev/null || true)"
        fi
        if [ -n "$_pid" ] && kill -0 "$_pid" 2>/dev/null; then
            log_error "Another agent8088 installer is already running (pid $_pid)."
            log_info "Wait for it to finish. If it is not running any more, remove the lock and re-run:"
            log_info "  rm -rf \"$INSTALL_LOCK_DIR\""
            exit 1
        fi
        log_warn "Removing a stale installer lock left by an interrupted run"
        rm -rf "$INSTALL_LOCK_DIR"
        if ! mkdir "$INSTALL_LOCK_DIR" 2>/dev/null; then
            log_error "Could not take the installer lock at $INSTALL_LOCK_DIR"
            log_info "Another installer may have just started. If not: rm -rf \"$INSTALL_LOCK_DIR\""
            exit 1
        fi
    fi
    echo "$$" > "$INSTALL_LOCK_DIR/pid" 2>/dev/null || true
    INSTALL_LOCK_HELD=true
}

release_install_lock() {
    if [ "$INSTALL_LOCK_HELD" = true ]; then
        rm -rf "$INSTALL_LOCK_DIR" 2>/dev/null || true
        INSTALL_LOCK_HELD=false
    fi
}

# ----------------------------------------------------------------------------
# Install log
# ----------------------------------------------------------------------------
init_install_log() {
    if [ -f "$INSTALL_LOG" ]; then
        mv -f "$INSTALL_LOG" "$INSTALL_LOG.prev" 2>/dev/null || true
    fi
    if ! { echo "agent8088 install log, started $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
           echo "branch=$BRANCH uname=$(uname -sm 2>/dev/null)"; } > "$INSTALL_LOG" 2>/dev/null; then
        log_warn "Cannot write $INSTALL_LOG - command output will not be kept"
        INSTALL_LOG="/dev/null"
    fi
}

# Output files of run_logged calls, removed when the installer exits.
_STEP_LOGS=()
LAST_STEP_LOG=""

# Run a command under run_with_timeout with its output captured instead of
# thrown away: into a per-step file (LAST_STEP_LOG, for show_step_failure) and
# appended to INSTALL_LOG. stdin is /dev/null: under `curl | bash` stdin is the
# rest of this script, and a child that reads it eats the installer.
#
# RUN_LOGGED_FOREGROUND=true switches to run_with_timeout_foreground with the
# terminal as stdin, for a git that has to ask for credentials (see
# probe_repo_access). Call at statement level (`run_logged ... || rc=$?`):
# LAST_STEP_LOG and _STEP_LOGS are lost in a subshell.
RUN_LOGGED_FOREGROUND=false
run_logged() {
    local _secs="$1"; shift
    local _rc=0
    LAST_STEP_LOG="$(mktemp 2>/dev/null || echo "/tmp/agent8088-step.$$.${#_STEP_LOGS[@]}")"
    _STEP_LOGS+=("$LAST_STEP_LOG")
    if [ "$RUN_LOGGED_FOREGROUND" = true ] && (: </dev/tty) 2>/dev/null; then
        run_with_timeout_foreground "$_secs" "$@" >"$LAST_STEP_LOG" 2>&1 </dev/tty || _rc=$?
    else
        run_with_timeout "$_secs" "$@" >"$LAST_STEP_LOG" 2>&1 </dev/null || _rc=$?
    fi
    { echo ""; echo "\$ $*"; cat "$LAST_STEP_LOG"; echo "[exit $_rc]"; } >> "$INSTALL_LOG" 2>/dev/null || true
    return $_rc
}

# Print what a failed step said: its last lines, a diagnosis of the usual
# causes, and where the full log is.
show_step_failure() {
    local _file="${1:-$LAST_STEP_LOG}" _lines="${2:-20}"
    if [ -n "$_file" ] && [ -s "$_file" ]; then
        echo "  ---- last $_lines lines of output ----"
        tail -n "$_lines" "$_file" | sed 's/^/  | /'
        echo "  ----"
    fi
    diagnose_install_output "$_file"
    if [ "$INSTALL_LOG" != "/dev/null" ]; then
        log_info "Full log: $INSTALL_LOG"
    fi
}

# Name the common root causes from a step's output. Each one otherwise surfaces
# as a page of resolver or TLS noise that never says what to change.
diagnose_install_output() {
    local _file="$1"
    [ -n "$_file" ] && [ -f "$_file" ] || return 0
    if grep -qiE 'certificate verify failed|UnknownIssuer|invalid peer certificate|unable to get local issuer|self[- ]signed certificate|SSL certificate problem|CERTIFICATE_VERIFY_FAILED' "$_file"; then
        log_warn "TLS certificate check failed - usually a corporate proxy or antivirus that re-signs HTTPS."
        log_info "  Trust the system certificate store:  $(_install_cmd_with UV_NATIVE_TLS=1)"
        log_info "  Or name your CA bundle:  export SSL_CERT_FILE=/path/to/ca.pem GIT_SSL_CAINFO=/path/to/ca.pem"
        return 0
    fi
    if grep -qi 'No space left on device' "$_file"; then
        log_warn "The disk is full."
        log_info "  Free about 4 GB (df -h \"$AGENT8088_HOME\"), then re-run: $INSTALL_CMD"
        return 0
    fi
    if grep -qiE 'no matching distribution|no solution found|requires-python|has no wheels|no wheels with a matching|not compatible with|unsupported python' "$_file"; then
        log_warn "A dependency has no build for this Python version or platform."
        log_info "  Python 3.11 or 3.12 is the safe choice. Check the venv's version: \"$INSTALL_DIR/venv/bin/python\" --version"
        log_info "  To start over on a fresh Python: rm -rf \"$INSTALL_DIR/venv\", then re-run: $INSTALL_CMD"
        return 0
    fi
    if grep -qiE 'could not resolve host|dns error|name or service not known|temporary failure in name resolution|connection refused|network is unreachable|connection reset|operation timed out|error sending request|failed to fetch' "$_file"; then
        log_warn "A download failed - the network, a VPN or a firewall blocked it."
        if [ -z "${HTTPS_PROXY:-}" ]; then
            log_info "  Behind a proxy? export HTTPS_PROXY=http://proxy.example:8080, then re-run."
        else
            log_info "  Check that the proxy ${HTTPS_PROXY##*@} is reachable, then re-run."
        fi
        return 0
    fi
    if grep -qiE 'permission denied|EACCES|operation not permitted|read-only file system' "$_file"; then
        log_warn "A path is not writable - often files left root-owned by an earlier sudo run."
        log_info "  Fix ownership:  sudo chown -R \"$(id -un 2>/dev/null || echo "$USER")\" \"$AGENT8088_HOME\""
        return 0
    fi
}

# ----------------------------------------------------------------------------
# Stage tracking + traps
# ----------------------------------------------------------------------------
# set -e on its own ends the run silently at whatever command failed, so a user
# saw the last stage's "-> Installing ..." line and then a prompt. The traps turn
# that into "Install stopped during <stage> (line N)" plus the command to re-run.
#
# ERR only records the line. It fires exactly where set -e would (never for
# `|| true`, `|| rc=$?`, `if` conditions or `&&` lists), and with errtrace it is
# also inherited into $(...) subshells, where set -e is not -- so it must not
# print anything itself; the EXIT trap decides whether to report.
_INSTALL_ERR_LINE=""
_INSTALL_STOP_REPORTED=false

_enter_stage() {
    STAGE="$1"
    _INSTALL_ERR_LINE=""
}

_report_install_stop() {
    local _rc="$1" _where=""
    [ -n "$_INSTALL_ERR_LINE" ] && _where=" (line $_INSTALL_ERR_LINE)"
    echo ""
    log_error "Install stopped during $STAGE$_where, exit $_rc."
    log_info "Re-run the same command to resume: $INSTALL_CMD"
    if [ "$INSTALL_LOG" != "/dev/null" ]; then
        log_info "Log: $INSTALL_LOG"
    fi
    log_info "If agent8088 was already installed, start it and enter /doctor to check your setup."
}

_on_install_exit() {
    local _rc=$?
    trap - EXIT
    if [ "$_rc" -ne 0 ] && [ -n "$STAGE" ] && [ "$_INSTALL_STOP_REPORTED" != true ]; then
        _report_install_stop "$_rc"
    fi
    release_install_lock
    [ "${#_STEP_LOGS[@]}" -gt 0 ] && rm -f "${_STEP_LOGS[@]}" 2>/dev/null
    exit "$_rc"
}

_on_install_signal() {
    local _rc="$1"
    trap - INT TERM
    # The run_with_timeout watchdog fallback starts the command in the
    # background, where a non-interactive shell ignores SIGINT; take it down
    # rather than leave a uv or npm running on after the installer is gone.
    if [ -n "$_RWT_CHILD_PID" ]; then
        kill -TERM "$_RWT_CHILD_PID" 2>/dev/null || true
    fi
    if [ -n "$STAGE" ]; then
        echo ""
        log_error "Install interrupted during $STAGE."
        log_info "Re-run the same command to resume: $INSTALL_CMD"
        _INSTALL_STOP_REPORTED=true
    fi
    exit "$_rc"
}

install_traps() {
    set -E
    trap '_INSTALL_ERR_LINE=$LINENO' ERR
    trap '_on_install_exit' EXIT
    trap '_on_install_signal 130' INT
    trap '_on_install_signal 143' TERM
}

# ----------------------------------------------------------------------------
# Public repository access
# ----------------------------------------------------------------------------
# Echoes one of: tls access auth network unknown. Order matters: a TLS failure
# also says "unable to access", and GitHub answers "Repository not found" (404)
# to a logged-in account that lacks access, which no password prompt can fix.
classify_git_error() {
    local _text="$1"
    if printf '%s' "$_text" | grep -qiE 'SSL certificate problem|certificate verify|unable to get local issuer|server certificate verification failed'; then
        echo tls
    elif printf '%s' "$_text" | grep -qiE 'repository not found|repository .* does not exist'; then
        echo access
    elif printf '%s' "$_text" | grep -qiE 'authentication failed|could not read username|could not read password|terminal prompts disabled|invalid username or password|returned error: 40[13]|permission denied \(publickey\)|permission to .* denied'; then
        echo auth
    elif printf '%s' "$_text" | grep -qiE 'could not resolve|failed to connect|connection timed out|connection refused|network is unreachable|operation timed out|proxy|unable to access'; then
        echo network
    else
        echo unknown
    fi
}

_print_repo_auth_help() {
    log_info "This repository is public and needs no GitHub token."
    log_info "Check stale github.com credentials, Git URL rewrites (git config --get-regexp url),"
    log_info "and your proxy configuration, then re-run."
    log_info "Re-run: $INSTALL_CMD"
}

# Check the public repository and branch BEFORE clone/fetch so missing branches,
# TLS failures, and credential/proxy misconfiguration have distinct guidance.
#
# The first probe is non-interactive: a credential prompt from a command under
# `timeout` lands in a background process group and is stopped (SIGTTIN), which
# looks like a hang. Stored credentials (gh, osxkeychain, libsecret, an SSH
# agent) still work. Public access needs no interactive sign-in.
probe_repo_access() {
    log_info "Checking access to $REPO_URL (branch $BRANCH)..."
    local _rc=0 _kind
    run_logged 60 env GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never \
        GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes}" \
        git ls-remote --heads "$REPO_URL" "$BRANCH" || _rc=$?
    if [ "$_rc" -eq 0 ]; then
        _check_branch_listed
        return 0
    fi
    if [ "$_rc" -eq 124 ]; then
        log_error "Timed out reaching github.com while checking the repository."
        log_info "Check your connection, VPN or proxy (HTTPS_PROXY), then re-run: $INSTALL_CMD"
        exit 1
    fi
    _kind="$(classify_git_error "$(cat "$LAST_STEP_LOG" 2>/dev/null)")"
    case "$_kind" in
        access)
            log_error "GitHub could not find the public repository at $REPO_URL."
            show_step_failure
            log_info "This is a public repository. Check the URL in your browser and your Git/proxy configuration."
            log_info "No private-repository membership or GitHub token is required."
            log_info "Re-run: $INSTALL_CMD"
            ;;
        auth)
            log_error "Git reported an authentication error accessing $REPO_URL."
            show_step_failure
            _print_repo_auth_help
            ;;
        tls)
            log_error "git could not verify github.com's TLS certificate."
            show_step_failure
            ;;
        network)
            log_error "Could not reach github.com."
            show_step_failure
            log_info "Re-run: $INSTALL_CMD"
            ;;
        *)
            log_error "git ls-remote $REPO_URL failed (exit $_rc)."
            show_step_failure
            log_info "Re-run: $INSTALL_CMD"
            ;;
    esac
    exit 1
}

_check_branch_listed() {
    if awk -v ref="refs/heads/$BRANCH" '$2 == ref { found = 1 } END { exit !found }' "$LAST_STEP_LOG" 2>/dev/null; then
        log_success "Repository reachable; branch $BRANCH exists"
        return 0
    fi
    log_error "Branch '$BRANCH' does not exist in $REPO_URL."
    log_info "Use an existing branch: --branch AGENT8088-v1.4 (or AGENT8088_BRANCH=AGENT8088-v1.4)"
    log_info "List them: git ls-remote --heads $REPO_URL"
    exit 1
}

# ----------------------------------------------------------------------------
# Pre-flight: disk space and connectivity (ports Test-DiskSpace and
# Test-HostConnectivity from install.ps1)
# ----------------------------------------------------------------------------
# The full install (Python, Playwright/Chromium, node_modules, embedding model)
# needs roughly 3-4 GB. Unchecked, a full disk fails partway through with a
# cryptic error from uv or npm that never names the cause. Returns 1 when there
# is clearly not enough; a check that cannot run warns and passes.
check_disk_space() {
    [ "${AGENT8088_SKIP_DISK_CHECK:-}" = "1" ] && return 0
    local _need_kb=$((4 * 1024 * 1024)) _dir="$AGENT8088_HOME" _avail
    # An update already has most of it on disk.
    [ -d "$INSTALL_DIR/venv" ] && _need_kb=$((1024 * 1024))
    while [ ! -d "$_dir" ] && [ "$_dir" != "/" ] && [ "$_dir" != "." ]; do
        _dir="$(dirname "$_dir")"
    done
    if ! command -v df >/dev/null 2>&1; then
        log_warn "df is not available - skipping the free-space check"
        return 0
    fi
    _avail="$(df -Pk "$_dir" 2>/dev/null | awk 'NR==2 {print $4}')"
    case "$_avail" in
        ''|*[!0-9]*)
            log_warn "Could not read the free space for $_dir - skipping the check"
            return 0
            ;;
    esac
    if [ "$_avail" -lt "$_need_kb" ]; then
        log_error "Only $((_avail / 1024)) MB free on the disk holding $_dir; agent8088 needs about $((_need_kb / 1024 / 1024)) GB"
        log_info "(Python, Playwright/Chromium, node_modules and the embedding model)."
        log_info "Free up space, or install on another disk: $(_install_cmd_with AGENT8088_HOME=/path/on/bigger/disk/agent8088)"
        log_info "To skip this check: $(_install_cmd_with AGENT8088_SKIP_DISK_CHECK=1)"
        return 1
    fi
    return 0
}

# A short probe of the hosts the mandatory stages download from, so a dead
# network or a missing proxy is named up front instead of after a multi-minute
# download timeout. Warns only: a probe can be wrong where a real download works.
check_connectivity() {
    command -v curl >/dev/null 2>&1 || return 0
    local _host _rc _bad="" _tls=false
    for _host in github.com astral.sh; do
        _rc=0
        curl -sS -I -o /dev/null --connect-timeout 5 --max-time 10 "https://$_host" 2>/dev/null || _rc=$?
        case "$_rc" in
            0) ;;
            35|51|53|54|58|59|60|77|83|90|91) _tls=true; _bad="$_bad $_host" ;;
            *) _bad="$_bad $_host" ;;
        esac
    done
    [ -z "$_bad" ] && return 0
    for _host in $_bad; do
        log_warn "Cannot reach https://$_host - check your network, VPN or firewall."
    done
    if [ "$_tls" = true ]; then
        log_info "TLS verification failed: a corporate proxy or antivirus is likely re-signing HTTPS."
        log_info "  Trust the system certificate store:  $(_install_cmd_with UV_NATIVE_TLS=1)"
        log_info "  Or name your CA bundle:  export SSL_CERT_FILE=/path/to/ca.pem GIT_SSL_CAINFO=/path/to/ca.pem"
    elif [ -z "${HTTPS_PROXY:-}" ]; then
        log_info "Behind a proxy? export HTTPS_PROXY=http://proxy.example:8080, then re-run."
    fi
    log_warn "The install will likely fail at a download step until this is fixed."
    return 0
}

# ----------------------------------------------------------------------------
# Completion stamps for npm/build outputs
# ----------------------------------------------------------------------------
# A directory's existence is not proof it is complete: a Ctrl-C'd `npm install`
# leaves a half-populated node_modules and an interrupted build a partial dist,
# and both used to be "already present" on every later run. A stamp is written
# only after the step succeeds, recording what it was built from, and a rerun
# redoes the step when the stamp is missing or names different inputs.
_fingerprint_file() {
    [ -f "$1" ] || return 1
    cksum < "$1" | awk '{print $1 "-" $2}'
}

_stamp_matches() {
    local _stamp="$1" _want="$2"
    [ -n "$_want" ] && [ -f "$_stamp" ] && [ "$(cat "$_stamp" 2>/dev/null)" = "$_want" ]
}

_write_stamp() {
    printf '%s\n' "$2" > "$1" 2>/dev/null || log_warn "Could not write $1 - a rerun will redo this step"
}

# Lockfile (or package.json) fingerprint for an npm project directory.
_npm_inputs_fingerprint() {
    _fingerprint_file "$1/package-lock.json" 2>/dev/null \
        || _fingerprint_file "$1/package.json" 2>/dev/null \
        || echo "none"
}

# ----------------------------------------------------------------------------
# apt-get, without a bare sudo
# ----------------------------------------------------------------------------
# A bare `sudo apt-get ... >/dev/null 2>&1` can sit on a password prompt nobody
# sees, or fail on a fresh container/cloud image that ships with no package
# lists at all. This goes through _privileged_run_mode like the Playwright deps
# do, refreshes the lists first when they are empty, and once more if the
# install fails (stale lists 404 on rotated packages).
_APT_UPDATED=false
_apt_install() {
    local _secs="$1"; shift
    local _mode _rc=0 _authed=0
    local _priv=()
    _mode="$(_privileged_run_mode)"
    case "$_mode" in
        direct) ;;
        sudo) _priv=(sudo -n) ;;
        prompt)
            log_info "Installing $* needs sudo - you may be prompted for your password."
            if [ -t 0 ]; then
                run_with_timeout_foreground "$T_PIP" sudo -v && _authed=1
            else
                run_with_timeout_foreground "$T_PIP" sudo -v </dev/tty && _authed=1
            fi
            if [ "$_authed" -ne 1 ]; then
                log_warn "sudo authentication failed or timed out - not installing $*"
                return 1
            fi
            _priv=(sudo -n)
            ;;
        *)
            log_warn "Installing $* needs root, and there is no terminal to ask for a sudo password"
            log_info "  Run it yourself: sudo apt-get update && sudo apt-get install -y $*"
            return 1
            ;;
    esac
    if [ "$_APT_UPDATED" != true ] && ! ls /var/lib/apt/lists/*_Packages >/dev/null 2>&1; then
        _APT_UPDATED=true
        run_logged "$_secs" ${_priv[@]+"${_priv[@]}"} env DEBIAN_FRONTEND=noninteractive apt-get update -qq || true
    fi
    run_logged "$_secs" ${_priv[@]+"${_priv[@]}"} env DEBIAN_FRONTEND=noninteractive \
        apt-get install -y -qq "$@" || _rc=$?
    if [ "$_rc" -ne 0 ] && [ "$_APT_UPDATED" != true ]; then
        _APT_UPDATED=true
        run_logged "$_secs" ${_priv[@]+"${_priv[@]}"} env DEBIAN_FRONTEND=noninteractive apt-get update -qq || true
        _rc=0
        run_logged "$_secs" ${_priv[@]+"${_priv[@]}"} env DEBIAN_FRONTEND=noninteractive \
            apt-get install -y -qq "$@" || _rc=$?
    fi
    return $_rc
}

is_termux() {
    [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"com.termux/files/usr"* ]]
}

prompt_yes_no() {
    local question="$1"
    local default="${2:-yes}"
    local prompt_suffix answer=""
    case "$default" in
        y|Y|yes|YES|true|1) prompt_suffix="[Y/n]" ;;
        *) prompt_suffix="[y/N]" ;;
    esac
    if [ "$IS_INTERACTIVE" = true ]; then
        read -r -p "$question $prompt_suffix " answer || answer=""
    elif [ -r /dev/tty ] && [ -w /dev/tty ]; then
        printf "%s %s " "$question" "$prompt_suffix" > /dev/tty
        IFS= read -r answer < /dev/tty || answer=""
    else
        answer=""
    fi
    if [ -z "$answer" ]; then
        case "$default" in y|Y|yes|YES|true|1) return 0 ;; *) return 1 ;; esac
    fi
    case "$answer" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

print_banner() {
    echo ""
    echo -e "\033[0;35m\033[1m"
    echo "┌─────────────────────────────────────────────────────────┐"
    echo "│             ⚡ Agent8088 Installer                       │"
    echo "├─────────────────────────────────────────────────────────┤"
    echo "│  A local AI agent by Palindrome Research Labs.          │"
    echo "└─────────────────────────────────────────────────────────┘"
    echo -e "\033[0m"
}

# ----------------------------------------------------------------------------
# OS detection
# ----------------------------------------------------------------------------
detect_os() {
    case "$(uname -s)" in
        Linux*)
            if is_termux; then
                OS="android"; DISTRO="termux"
            else
                OS="linux"
                if [ -f /etc/os-release ]; then
                    # Read in a subshell. Sourcing it directly defines NAME,
                    # VERSION, ID, PRETTY_NAME, HOME_URL and more in the
                    # installer's own shell, where they can collide with names
                    # used later -- a distro file is not ours to trust with our
                    # namespace.
                    DISTRO="$(. /etc/os-release 2>/dev/null && printf '%s' "${ID:-unknown}")"
                    DISTRO_VERSION="$(. /etc/os-release 2>/dev/null && printf '%s' "${VERSION_ID:-}")"
                else
                    DISTRO="unknown"; DISTRO_VERSION=""
                fi
            fi
            ;;
        Darwin*)
            OS="macos"; DISTRO="macos"
            ;;
        CYGWIN*|MINGW*|MSYS*)
            OS="windows"; DISTRO="windows"
            log_error "Windows detected. Please use the PowerShell installer:"
            log_info "  powershell -ExecutionPolicy Bypass -c \"irm https://raw.githubusercontent.com/palindrome-rl/AGENT8088/AGENT8088-v1.4/install.ps1 | iex\""
            exit 1
            ;;
        *)
            # Previously this warned and carried on, so a BSD reached the uv/venv
            # stages and failed there with something that named neither the OS nor
            # the real problem. Refuse here, where the message can be useful.
            log_error "Unsupported operating system: $(uname -s)"
            log_info "Supported: Linux, macOS, WSL2. Windows uses install.ps1."
            log_info "On another Unix, install manually:  pip install agent8088"
            exit 1
            ;;
    esac
    log_success "Detected: $OS ($DISTRO)"
}

# ----------------------------------------------------------------------------
# Stage 1: Install uv (managed, into ~/.agent8088/bin)
# ----------------------------------------------------------------------------
install_uv() {
    if [ "$DISTRO" = "termux" ]; then
        log_info "Termux detected — using Python's stdlib venv + pip instead of uv"
        UV_CMD=""
        return 0
    fi

    local _managed_uv="$AGENT8088_HOME/bin/uv"
    if [ -x "$_managed_uv" ]; then
        UV_CMD="$_managed_uv"
        log_success "Managed uv found ($($UV_CMD --version 2>/dev/null))"
        return 0
    fi

    log_info "Installing managed uv into $AGENT8088_HOME/bin ..."
    mkdir -p "$AGENT8088_HOME/bin"

    # Download to temp file first — `curl | sh` masks curl failures (sh exits 0
    # on empty stdin).
    local _uv_installer
    _uv_installer="$(mktemp 2>/dev/null || echo "/tmp/agent8088-uv.$$.sh")"
    # Routed through _download_file (curl-or-wget, same TLS/proto pin as the
    # Node tarball download below) rather than bare curl: a curl-less-but-
    # wget-having host would otherwise die right here, on this mandatory
    # bootstrap step, before ever reaching the fallback Part B protects.
    if ! _download_file "https://astral.sh/uv/install.sh" "$_uv_installer" 120; then
        log_error "Failed to download uv installer from https://astral.sh/uv/install.sh"
        log_info "Install manually: https://docs.astral.sh/uv/getting-started/installation/"
        rm -f "$_uv_installer"
        exit 1
    fi
    _uv_boot_rc=0
    run_with_timeout "$T_UV_BOOT" \
        env UV_UNMANAGED_INSTALL="$AGENT8088_HOME/bin" sh "$_uv_installer" >/dev/null 2>&1 \
        || _uv_boot_rc=$?
    if [ "$_uv_boot_rc" -eq 124 ]; then
        log_error "The uv installer timed out after $((T_UV_BOOT / 60))m"
        log_info "Install manually: https://docs.astral.sh/uv/getting-started/installation/"
        rm -f "$_uv_installer"
        exit 1
    fi
    if [ "$_uv_boot_rc" -eq 0 ]; then
        rm -f "$_uv_installer"
        if [ -x "$_managed_uv" ]; then
            UV_CMD="$_managed_uv"
            log_success "Managed uv installed ($($UV_CMD --version 2>/dev/null))"
        else
            log_error "uv installer reported success but binary not found at $_managed_uv"
            exit 1
        fi
    else
        log_error "Failed to install uv"
        log_info "Install manually: https://docs.astral.sh/uv/getting-started/installation/"
        rm -f "$_uv_installer"
        exit 1
    fi
}

# ----------------------------------------------------------------------------
# Stage 2: Find or install Python
# ----------------------------------------------------------------------------
check_python() {
    if [ "$DISTRO" = "termux" ]; then
        log_info "Checking Termux Python..."
        if command -v python >/dev/null 2>&1; then
            PYTHON_PATH="$(command -v python)"
            if "$PYTHON_PATH" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
                log_success "Python found: $("$PYTHON_PATH" --version 2>/dev/null)"
                return 0
            fi
        fi
        log_info "Installing Python via pkg..."
        pkg install -y python >/dev/null
        PYTHON_PATH="$(command -v python)"
        log_success "Python installed: $("$PYTHON_PATH" --version 2>/dev/null)"
        return 0
    fi

    log_info "Checking Python $PYTHON_VERSION..."
    if PYTHON_PATH="$("$UV_CMD" python find "$PYTHON_VERSION" 2>/dev/null)"; then
        log_success "Python found: $("$PYTHON_PATH" --version 2>/dev/null)"
        return 0
    fi

    # Bounded and logged: `uv python install` downloads a ~30 MB CPython build,
    # and it used to run unbounded with its output on /dev/null -- a stalled
    # download hung here, and a TLS or proxy failure said only "Failed to find
    # or install Python".
    local _ver _rc _failed_log=""
    for _ver in "$PYTHON_VERSION" "3.12"; do
        log_info "Installing Python $_ver via uv..."
        _rc=0
        run_logged "$T_VENV" "$UV_CMD" python install "$_ver" || _rc=$?
        if [ "$_rc" -eq 0 ] && PYTHON_PATH="$("$UV_CMD" python find "$_ver" 2>/dev/null)"; then
            log_success "Python installed: $("$PYTHON_PATH" --version 2>/dev/null)"
            return 0
        fi
        _failed_log="$LAST_STEP_LOG"
        if [ "$_rc" -eq 124 ]; then
            log_warn "uv python install $_ver timed out after $((T_VENV / 60))m"
        else
            log_warn "uv python install $_ver failed (exit $_rc)"
        fi
    done

    # Fallback: any interpreter uv can see, then any system Python >= 3.10.
    log_info "Trying fallback Python versions..."
    for fallback_ver in "${PYTHON_FALLBACK_VERSIONS[@]}"; do
        if PYTHON_PATH="$("$UV_CMD" python find "$fallback_ver" 2>/dev/null)"; then
            log_success "Found fallback: $("$PYTHON_PATH" --version 2>/dev/null)"
            return 0
        fi
    done
    local _cand
    for _cand in python3.12 python3.11 python3.13 python3.10 python3; do
        command -v "$_cand" >/dev/null 2>&1 || continue
        if "$_cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
            PYTHON_PATH="$(command -v "$_cand")"
            log_warn "Using the system $("$PYTHON_PATH" --version 2>/dev/null) at $PYTHON_PATH (uv could not download Python $PYTHON_VERSION)"
            return 0
        fi
    done

    log_error "Could not find or install Python 3.10+ (uv python install $PYTHON_VERSION failed)."
    show_step_failure "$_failed_log"
    log_info "Install Python 3.11 or 3.12 yourself (python.org, brew install python@3.12,"
    log_info "or sudo apt install python3.12), then re-run: $INSTALL_CMD"
    exit 1
}

# ----------------------------------------------------------------------------
# Stage 3: Install git
# ----------------------------------------------------------------------------
check_git() {
    log_info "Checking Git..."
    if command -v git >/dev/null 2>&1 && git --version >/dev/null 2>&1; then
        log_success "Git $(git --version | awk '{print $3}') found"
        return 0
    fi

    log_warn "Git not found"
    if [ "$DISTRO" = "termux" ]; then
        log_info "Installing Git via pkg..."
        pkg install -y git >/dev/null 2>&1 || true
        if command -v git >/dev/null 2>&1; then
            log_success "Git installed"
            return 0
        fi
    fi

    # Try automatic install
    log_info "Attempting to install Git automatically..."
    case "$OS" in
        macos)
            if command -v brew >/dev/null 2>&1; then
                log_info "Installing Git via Homebrew..."
                brew install git >/dev/null 2>&1 || true
            fi
            if command -v git >/dev/null 2>&1; then
                log_success "Git installed via Homebrew"
                return 0
            fi
            if command -v xcode-select >/dev/null 2>&1; then
                log_info "Requesting Apple Command Line Tools..."
                log_info "If a macOS dialog appears, click \"Install\"."
                xcode-select --install >/dev/null 2>&1 || true
                local waited=0
                while [ "$waited" -lt 300 ]; do
                    if command -v git >/dev/null 2>&1 && git --version >/dev/null 2>&1; then
                        log_success "Git installed via Command Line Tools"
                        return 0
                    fi
                    sleep 5; waited=$((waited + 5))
                done
            fi
            ;;
        linux)
            local sudo_cmd=""
            [ "$(id -u 2>/dev/null || echo 1000)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo_cmd="sudo"
            case "$DISTRO" in
                ubuntu|debian)
                    log_info "Installing Git via apt..."
                    _apt_install "$T_PIP" git || true
                    ;;
                fedora)
                    log_info "Installing Git via dnf..."
                    $sudo_cmd dnf install -y git >/dev/null 2>&1 || true
                    ;;
                arch)
                    log_info "Installing Git via pacman..."
                    $sudo_cmd pacman -S --noconfirm git >/dev/null 2>&1 || true
                    ;;
            esac
            if command -v git >/dev/null 2>&1; then
                log_success "Git installed"
                return 0
            fi
            ;;
    esac

    log_error "Could not install Git automatically. Please install it manually:"
    case "$OS" in
        linux)
            case "$DISTRO" in
                ubuntu|debian) log_info "  sudo apt install git" ;;
                fedora)       log_info "  sudo dnf install git" ;;
                arch)         log_info "  sudo pacman -S git" ;;
                *)            log_info "  Use your package manager to install git" ;;
            esac
            ;;
        android) log_info "  pkg install git" ;;
        macos)   log_info "  xcode-select --install  (or: brew install git)" ;;
    esac
    exit 1
}

# ----------------------------------------------------------------------------
# Stage 4: Clone repo
# ----------------------------------------------------------------------------
clone_repo() {
    log_info "Installing to $INSTALL_DIR..."

    # This public repository does not need interactive GitHub credentials.

    # An interrupted previous clone leaves .git with no initial commit.
    if [ -d "$INSTALL_DIR/.git" ] && ! git -C "$INSTALL_DIR" rev-parse --verify HEAD >/dev/null 2>&1; then
        local backup_dir="${INSTALL_DIR}.broken-$(date -u +%Y%m%d-%H%M%S)"
        log_warn "Existing checkout at $INSTALL_DIR has no commits (interrupted clone)."
        log_warn "Moving it aside to $backup_dir before re-cloning."
        mv "$INSTALL_DIR" "$backup_dir"
    fi

    if [ -d "$INSTALL_DIR/.git" ]; then
        log_info "Existing installation found, updating..."
        cd "$INSTALL_DIR"
        git config core.autocrlf false
        if [ -n "$(git status --porcelain)" ]; then
            # Clear unmerged index entries from a previous conflict
            if [ -n "$(git ls-files --unmerged)" ]; then
                log_info "Clearing unmerged index entries..."
                git reset -q
            fi
            log_info "Local changes detected, stashing before update..."
            if ! git stash push --include-untracked -m "agent8088-install-autostash-$(date -u +%Y%m%d-%H%M%S)"; then
                log_error "Could not stash local installation changes; refusing to update."
                exit 1
            fi
        fi
        if ! git remote set-url origin "$REPO_URL"; then
            log_error "Could not configure the Agent8088 remote; refusing to update."
            exit 1
        fi
        probe_repo_access
        # GIT_HTTP_LOW_SPEED_* bounds the byte-moving part; this bounds the rest
        # (ref negotiation, local object write), which those variables do not cover.
        local _git_rc=0
        run_logged "$T_GIT" git fetch --depth 1 origin "$BRANCH" || _git_rc=$?
        if [ "$_git_rc" -ne 0 ]; then
            if [ "$_git_rc" -eq 124 ]; then
                log_error "git fetch timed out after $((T_GIT / 60))m"
                log_info "On a slow link, re-run with: $(_install_cmd_with AGENT8088_TIMEOUT_SCALE=3)"
            else
                log_error "git fetch failed (exit $_git_rc)"
            fi
            show_step_failure
            exit 1
        fi
        if ! git checkout -B "$BRANCH" FETCH_HEAD; then
            log_error "Could not check out '$BRANCH'; update did not complete."
            exit 1
        fi
        if ! git reset --hard FETCH_HEAD; then
            log_error "Could not reset the installation to '$BRANCH'; update did not complete."
            exit 1
        fi
    else
        probe_repo_access
        log_info "Cloning Agent8088 repository (this can take a minute)..."
        if [ -e "$INSTALL_DIR" ]; then
            local saved_dir
            saved_dir="$(mktemp -d "${INSTALL_DIR}.saved.XXXXXX")" || exit 1
            log_warn "Preserving the incomplete installation at $saved_dir/checkout."
            mv "$INSTALL_DIR" "$saved_dir/checkout" || exit 1
        fi
        mkdir -p "$AGENT8088_HOME"
        local _git_rc=0
        run_logged "$T_GIT" git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR" || _git_rc=$?
        if [ "$_git_rc" -ne 0 ]; then
            if [ "$_git_rc" -eq 124 ]; then
                log_error "git clone timed out after $((T_GIT / 60))m"
                log_info "On a slow link, re-run with: $(_install_cmd_with AGENT8088_TIMEOUT_SCALE=3)"
            else
                log_error "git clone failed (exit $_git_rc)"
            fi
            show_step_failure
            exit 1
        fi
        cd "$INSTALL_DIR"
        git config core.autocrlf false
        FRESH_INSTALL=true
    fi
    # Nothing after repository setup should request Git credentials.
    RUN_LOGGED_FOREGROUND=false
    local installed_commit
    installed_commit="$(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    log_success "Repository ready at $INSTALL_DIR ($BRANCH@$installed_commit)"
}

# Classifies how a privileged command (currently just `playwright
# install-deps`) may run, before anything privileged is actually attempted:
#   direct  - already root, no sudo needed
#   sudo    - a NOPASSWD rule or an already-cached sudo timestamp; -n works
#   prompt  - sudo is present and would need a real password, but a real
#             terminal is attached to type it into (either this script's own
#             stdin, or /dev/tty when stdin is a `curl | bash` pipe)
#   skip    - no sudo binary, or no terminal anywhere to prompt on
#
# Kept separate from running anything so the caller can tell "safe
# non-interactively" apart from "would need to prompt" and pick a strategy
# BEFORE risking a privileged command that might block on input nobody can see.
_privileged_run_mode() {
    if [ "$(id -u 2>/dev/null || echo 1000)" -eq 0 ]; then
        echo "direct"
        return
    fi
    if ! command -v sudo >/dev/null 2>&1; then
        echo "skip"
        return
    fi
    if sudo -n true >/dev/null 2>&1; then
        echo "sudo"
        return
    fi
    if [ -t 0 ] || { [ -r /dev/tty ] && [ -w /dev/tty ]; }; then
        echo "prompt"
    else
        echo "skip"
    fi
}

# ----------------------------------------------------------------------------
# Stage 5: Create venv + install the package
# ----------------------------------------------------------------------------
install_deps() {
    local _py="$INSTALL_DIR/venv/bin/python"
    if [ "$DISTRO" = "termux" ]; then
        log_info "Creating venv (stdlib) and installing via pip..."
        run_with_timeout "$T_VENV" python -m venv "$INSTALL_DIR/venv" || {
            log_error "venv creation timed out or failed"; exit 1; }
        # shellcheck disable=SC1091
        . "$INSTALL_DIR/venv/bin/activate"
        # Cosmetic, and it failing must not abort an otherwise-fine install.
        run_with_timeout "$T_CORE_INSTALL" pip install --upgrade pip >/dev/null 2>&1 || true
        _core_rc=0
        run_logged "$T_CORE_INSTALL" pip install --upgrade --force-reinstall -e . || _core_rc=$?
        if [ "$_core_rc" -eq 124 ]; then
            log_error "pip install timed out after $((T_CORE_INSTALL / 60))m - a package download stalled."
            log_error "Retry on a slower link with: $(_install_cmd_with AGENT8088_TIMEOUT_SCALE=3)"
            show_step_failure
            exit 1
        elif [ "$_core_rc" -ne 0 ]; then
            log_error "pip install failed (exit $_core_rc)"
            show_step_failure
            exit 1
        fi
    else
        log_info "Creating venv and installing via uv..."
        # Re-running the installer over an existing install is a supported path —
        # the caller was told "Existing installation found, updating..." further
        # up. Plain `uv venv` contradicts that: it exits 2 with "A virtual
        # environment already exists ... Use --clear to replace it". With set -e
        # and output on /dev/null, that ended the installer here with no error
        # printed, no venv touched, and nothing to go on.
        #
        # --allow-existing reuses the venv, so an update keeps the packages it
        # already has instead of re-downloading them.
        if ! run_with_timeout "$T_VENV" "$UV_CMD" venv --python "$PYTHON_PATH" \
                --allow-existing "$INSTALL_DIR/venv" >/dev/null 2>&1 \
                || [ ! -x "$_py" ]; then
            # Reuse can legitimately fail: a venv built by a Python that has
            # since been removed or upgraded, or one left half-written by an
            # interrupted run. That is not something to hand back to the user as
            # a decision — rebuild it.
            log_warn "Existing virtualenv is not usable — rebuilding it"
            run_with_timeout "$T_VENV" "$UV_CMD" venv --python "$PYTHON_PATH" \
                    --clear "$INSTALL_DIR/venv" >/dev/null 2>&1 || {
                log_error "Could not create the virtualenv at $INSTALL_DIR/venv"
                log_error "Run this to see the underlying error:"
                log_error "  $UV_CMD venv --python $PYTHON_PATH --clear $INSTALL_DIR/venv"
                log_error "If it keeps failing, remove the install and start clean:"
                log_error "  agent8088 --uninstall"
                exit 1
            }
        fi
        # This is the stage that actually hangs: playwright's and ddgs's native
        # wheels plus mcp and Pillow. Mandatory, so a timeout is a hard failure
        # with a specific message rather than a skip.
        # Output goes to $INSTALL_LOG (it used to go to /dev/null), so a failure
        # can say WHY: the last lines, plus a diagnosis of TLS interception, a
        # full disk, or a dependency with no wheel for this Python.
        _core_rc=0
        run_logged "$T_CORE_INSTALL" "$UV_CMD" pip install --python "$_py" \
            --reinstall-package agent8088 -e "$INSTALL_DIR" || _core_rc=$?
        if [ "$_core_rc" -eq 124 ]; then
            log_error "uv pip install timed out after $((T_CORE_INSTALL / 60))m - a package download stalled."
            log_error "Retry on a slower link with: $(_install_cmd_with AGENT8088_TIMEOUT_SCALE=3)"
            show_step_failure
            log_error "Or see the underlying error with:"
            log_error "  $UV_CMD pip install --python $_py -e \"$INSTALL_DIR\""
            exit 1
        elif [ "$_core_rc" -ne 0 ]; then
            log_warn "uv pip install failed (exit $_core_rc); retrying with --reinstall"
            _core_rc=0
            run_logged "$T_CORE_INSTALL" "$UV_CMD" pip install --python "$_py" \
                --reinstall -e "$INSTALL_DIR" || _core_rc=$?
            if [ "$_core_rc" -ne 0 ]; then
                if [ "$_core_rc" -eq 124 ]; then
                    log_error "Retry also timed out after $((T_CORE_INSTALL / 60))m"
                    log_error "Retry on a slower link with: $(_install_cmd_with AGENT8088_TIMEOUT_SCALE=3)"
                else
                    log_error "Failed to install agent8088 (exit $_core_rc)"
                fi
                show_step_failure
                log_info "See the underlying error with:"
                log_info "  $UV_CMD pip install --python $_py -e \"$INSTALL_DIR\""
                exit 1
            fi
        fi
    fi
    log_success "agent8088 installed (editable)"

    # --- Gateway adapter Python extras (Slack, Discord, WhatsApp, Telegram) ---
    # The [gateway] extra from pyproject.toml: slack-bolt, slack-sdk, httpx,
    # discord.py, python-telegram-bot. Without these, runner.py:463-497 guards
    # each adapter with try/except ImportError and silently no-ops.
    log_info "Installing gateway adapter dependencies (Slack, Discord, WhatsApp, Telegram)..."
    _gw_rc=0
    if [ "$DISTRO" = "termux" ]; then
        run_with_timeout "$T_PIP" pip install -e ".[gateway]" >>"$INSTALL_LOG" 2>&1 </dev/null || _gw_rc=$?
    else
        run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
            -e "$INSTALL_DIR[gateway]" >>"$INSTALL_LOG" 2>&1 </dev/null || _gw_rc=$?
    fi
    if [ "$_gw_rc" -eq 0 ]; then
        GATEWAY_EXTRAS_INSTALLED=true
    else
        warn_stage "$_gw_rc" "$T_PIP" "Gateway adapter extras" \
            "Slack/Discord/Telegram adapters unavailable" \
            "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[gateway]\""
    fi
    [ "$GATEWAY_EXTRAS_INSTALLED" = true ] && log_success "Gateway adapters installed"

    # --- Keyless web search backend (optional [search] extra) ---
    # Installed everywhere so web_search keeps its no-key fallback; non-fatal
    # because ddgs->primp has no Android wheel and cannot build under Termux.
    log_info "Installing keyless web search backend (ddgs)..."
    _search_rc=0
    if [ "$DISTRO" = "termux" ]; then
        run_with_timeout "$T_PIP" pip install -e ".[search]" >>"$INSTALL_LOG" 2>&1 </dev/null || _search_rc=$?
    else
        run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
            -e "$INSTALL_DIR[search]" >>"$INSTALL_LOG" 2>&1 </dev/null || _search_rc=$?
    fi
    if [ "$_search_rc" -eq 0 ]; then
        SEARCH_EXTRAS_INSTALLED=true
    else
        warn_stage "$_search_rc" "$T_PIP" "Keyless web search backend (ddgs)" \
            "configure SearXNG or an API-key backend for web_search" \
            "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[search]\""
    fi
    [ "$SEARCH_EXTRAS_INSTALLED" = true ] && log_success "Keyless web search backend installed"

    # --- OCR (optional [ocr] extra) + recognition models ---
    # Lets a model without vision read attached images and scanned PDFs. Both
    # steps are non-fatal: ocr.available() reports the gap at runtime and the
    # attachment tells the model why it could not be read, which is a better
    # outcome than failing an install over an onnxruntime wheel that does not
    # exist for this platform.
    log_info "Installing OCR engine (optional, for models without vision)..."
    local _ocr_installed=false
    _ocr_rc=0
    if [ "$DISTRO" = "termux" ]; then
        run_with_timeout "$T_PIP" pip install -e ".[ocr]" >>"$INSTALL_LOG" 2>&1 </dev/null || _ocr_rc=$?
    else
        run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
            -e "$INSTALL_DIR[ocr]" >>"$INSTALL_LOG" 2>&1 </dev/null || _ocr_rc=$?
    fi
    if [ "$_ocr_rc" -eq 0 ]; then
        _ocr_installed=true
    else
        warn_stage "$_ocr_rc" "$T_PIP" "OCR engine" \
            "images attached to a non-vision model will report OCR as unavailable" \
            "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[ocr]\""
    fi
    if [ "$_ocr_installed" = true ]; then
        # RapidOCR fetches its models on first construction. Doing that here
        # rather than mid-conversation keeps the first OCR instant and lets a
        # machine that is offline later still work.
        log_info "Downloading OCR models (~90 MB)..."
        _ocr_models_rc=0
        run_with_timeout "$T_OCR_MODELS" "$_py" -c \
            "from rapidocr import RapidOCR; RapidOCR()" >>"$INSTALL_LOG" 2>&1 </dev/null || _ocr_models_rc=$?
        if [ "$_ocr_models_rc" -eq 0 ]; then
            OCR_INSTALLED=true
        else
            warn_stage "$_ocr_models_rc" "$T_OCR_MODELS" "OCR models" \
                "the first OCR will download them instead" \
                "$_py -c \"from rapidocr import RapidOCR; RapidOCR()\""
        fi
    fi
    [ "$OCR_INSTALLED" = true ] && log_success "OCR engine and models installed"

    # --- Memory backend (optional [mem0] extra) ---
    # The engine is recorded in config.txt either way, so a config asking for
    # mem0 can never outlive the extra that makes it work: without it memory
    # degrades to native silently at runtime, which is what the choice prevents.
    MEMORY_ENGINE="$(resolve_memory_choice)"
    if [ "$MEMORY_ENGINE" = "mem0" ]; then
        log_info "Installing the mem0 memory backend (mem0ai, ollama, qdrant)..."
        _mem0_rc=0
        if [ "$DISTRO" = "termux" ]; then
            run_with_timeout "$T_PIP" pip install -e ".[mem0]" >>"$INSTALL_LOG" 2>&1 </dev/null || _mem0_rc=$?
        else
            run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
                -e "$INSTALL_DIR[mem0]" >>"$INSTALL_LOG" 2>&1 </dev/null || _mem0_rc=$?
        fi
        if [ "$_mem0_rc" -eq 0 ]; then
            MEM0_INSTALLED=true
            log_success "mem0 memory backend installed"
            # Embeddings are nomic-embed-text on Ollama -- the model this install
            # already pulls once for native memory -- so there is no second model
            # to fetch here. Opting out with memory_mem0_embed_provider=fastembed
            # downloads the fastembed model on first use instead.
        else
            # Non-fatal: native needs nothing extra, so a wheel that will not
            # build here must not fail the install. Fall back to it honestly.
            MEMORY_ENGINE="native"
            warn_stage "$_mem0_rc" "$T_PIP" "mem0 memory backend" \
                "memory will use the native engine instead" \
                "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[mem0]\""
        fi
    else
        log_info "Using the native memory backend (SQLite, no extra downloads)."
    fi

    # --- LibreOffice (headless soffice) ---
    if [ "$(resolve_libreoffice_choice)" = "true" ]; then
        install_libreoffice
    elif [ "$DISTRO" = "termux" ]; then
        log_info "Skipping LibreOffice (no build for Android/Termux)."
    else
        log_info "Skipping LibreOffice."
        record_skip "LibreOffice" "not selected (optional, slow to install)" \
            "rerun with --with-libreoffice, or install manually from https://www.libreoffice.org/download/"
    fi

    # --- Repository context (optional [repository] extra) ---
    # repository_read is registered unconditionally, so without this the model is
    # told the tool exists and the first call spends a turn discovering it cannot
    # run. The dependency is small (~3.5 MB) and pure Python, so the usual reason
    # to leave an extra out -- a wheel that may not build here -- does not apply.
    # Still non-fatal: the tool reports the exact install command at runtime.
    log_info "Installing repository context support (optional, for repository_read)..."
    _repo_rc=0
    if [ "$DISTRO" = "termux" ]; then
        run_with_timeout "$T_PIP" pip install -e ".[repository]" >>"$INSTALL_LOG" 2>&1 </dev/null || _repo_rc=$?
    else
        run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
            -e "$INSTALL_DIR[repository]" >>"$INSTALL_LOG" 2>&1 </dev/null || _repo_rc=$?
    fi
    if [ "$_repo_rc" -eq 0 ]; then
        REPOSITORY_INSTALLED=true
        log_success "Repository context installed"
    else
        warn_stage "$_repo_rc" "$T_PIP" "repository context" \
            "repository_read will report the install command instead of running" \
            "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[repository]\""
    fi

    # --- Playwright (optional [browser] extra) + Chromium binary ---
    # playwright degrades gracefully at runtime (engine.py: _playwright_available()),
    # so it's an optional extra, not a core dep - a platform/Python combo without
    # wheels for it (e.g. Termux landing on a brand-new Python minor) shouldn't
    # fail the whole install.
    log_info "Installing Playwright (optional, for browse_page)..."
    local _playwright_installed=false
    _pw_rc=0
    if [ "$DISTRO" = "termux" ]; then
        run_with_timeout "$T_PIP" pip install -e ".[browser]" >>"$INSTALL_LOG" 2>&1 </dev/null || _pw_rc=$?
    else
        run_with_timeout "$T_PIP" "$UV_CMD" pip install --python "$_py" \
            -e "$INSTALL_DIR[browser]" >>"$INSTALL_LOG" 2>&1 </dev/null || _pw_rc=$?
    fi
    if [ "$_pw_rc" -eq 0 ]; then
        _playwright_installed=true
    else
        warn_stage "$_pw_rc" "$T_PIP" "Playwright" \
            "browse_page will show install instructions" \
            "$UV_CMD pip install --python $_py -e \"$INSTALL_DIR[browser]\""
    fi
    if [ "$_playwright_installed" = true ]; then
        log_info "Installing Playwright Chromium browser (~280 MB)..."
        _chromium_rc=0
        # Match engine.py's _exec_browser default so the browser this step
        # downloads is the one the runtime actually looks for - and so it
        # lives inside $AGENT8088_HOME, where uninstall already cleans up
        # rather than the OS-shared ms-playwright cache other tools may use.
        export PLAYWRIGHT_BROWSERS_PATH="$AGENT8088_HOME/playwright-browsers"
        run_with_timeout "$T_CHROMIUM" "$_py" -m playwright install chromium \
            >>"$INSTALL_LOG" 2>&1 </dev/null || _chromium_rc=$?
        if [ "$_chromium_rc" -eq 0 ]; then
            CHROMIUM_INSTALLED=true
        else
            warn_stage "$_chromium_rc" "$T_CHROMIUM" "Chromium browser" \
                "browse_page will show install instructions" \
                "$_py -m playwright install chromium"
        fi
        if [ "$CHROMIUM_INSTALLED" = true ] && [ "$OS" = "linux" ]; then
            log_info "Installing Playwright Chromium system dependencies..."
            local _priv_mode
            _priv_mode="$(_privileged_run_mode)"
            case "$_priv_mode" in
                direct)
                    run_with_timeout "$T_PIP" "$_py" -m playwright install-deps chromium \
                        >/dev/null 2>&1 || \
                        log_warn "Playwright system dependencies were not installed - run: playwright install-deps chromium"
                    ;;
                sudo)
                    # Passwordless: either a NOPASSWD sudoers rule, or a sudo
                    # timestamp already cached earlier in this same session. `-n`
                    # on the real command too, so a timestamp that expires
                    # between this check and the call fails closed instead of
                    # prompting.
                    run_with_timeout "$T_PIP" sudo -n "$_py" -m playwright install-deps chromium \
                        >/dev/null 2>&1 || \
                        log_warn "Playwright system dependencies were not installed - run: sudo playwright install-deps chromium"
                    ;;
                prompt)
                    # A real password is needed, and a real terminal is
                    # attached to type it into (either stdin, or /dev/tty when
                    # stdin is a `curl | bash` pipe). `sudo -v` only
                    # authenticates; it has no noisy output of its own to
                    # hide, so unlike every other stage here it must NOT be
                    # silenced with >/dev/null 2>&1 -- that would hide the
                    # "[sudo] password for" prompt behind what looks like a
                    # stalled install. Once the credential is cached, the
                    # actual install-deps run reuses the quiet `sudo -n` call
                    # from the passwordless case above.
                    log_info "Playwright's system dependencies need sudo - you may be prompted for your password."
                    local _sudo_authed=0
                    if [ -t 0 ]; then
                        run_with_timeout_foreground "$T_PIP" sudo -v && _sudo_authed=1
                    else
                        run_with_timeout_foreground "$T_PIP" sudo -v </dev/tty && _sudo_authed=1
                    fi
                    if [ "$_sudo_authed" -eq 1 ]; then
                        log_info "Authenticated - installing system packages (this may take a minute)..."
                        run_with_timeout "$T_PIP" sudo -n "$_py" -m playwright install-deps chromium \
                            >/dev/null 2>&1 || \
                            log_warn "Playwright system dependencies were not installed - run: sudo $_py -m playwright install-deps chromium"
                    else
                        log_warn "Playwright system dependencies were not installed (sudo authentication failed or timed out)"
                        log_info "  Run manually if browse_page needs it: sudo $_py -m playwright install-deps chromium"
                    fi
                    ;;
                *)
                    # No sudo at all, or no terminal to prompt on (fully
                    # non-interactive, e.g. CI) -- nothing to prompt into.
                    log_warn "Playwright system dependencies need a sudo password - skipping (no terminal to prompt on)"
                    log_info "  Run manually if browse_page needs it: sudo $_py -m playwright install-deps chromium"
                    ;;
            esac
        fi
        [ "$CHROMIUM_INSTALLED" = true ] && log_success "Chromium installed for browse_page"
    fi
}

# ----------------------------------------------------------------------------
# Stage 5b: Node.js (for WhatsApp bridge) + npm install
# ----------------------------------------------------------------------------
# WhatsApp's bridge is a Node.js process (Baileys). Without Node on PATH the
# adapter errors at connect() time. We ensure Node >= 20.11 is available
# (brew/package manager/download), then npm install in the bridge dir so
# node_modules is materialized for the bridge to require().
install_node_bridge() {
    # --- 1. Ensure Node >= 20.11 is available ------------------------------
    local _node_ok=false
    if command -v node >/dev/null 2>&1; then
        local _ver
        _ver="$(node --version 2>/dev/null | sed 's/^v//')"
        local _major="${_ver%%.*}"
        if [ -n "$_major" ] && [ "$_major" -ge 20 ]; then
            log_success "Node $_ver found on PATH"
            _node_ok=true
        else
            log_warn "Node $_ver found but < 20 - will install newer Node"
        fi
    fi

    # Check managed Node in $AGENT8088_HOME/node
    if [ "$_node_ok" = false ] && [ -x "$AGENT8088_HOME/node/bin/node" ]; then
        local _ver
        _ver="$("$AGENT8088_HOME/node/bin/node" --version 2>/dev/null | sed 's/^v//')"
        local _major="${_ver%%.*}"
        if [ -n "$_major" ] && [ "$_major" -ge 20 ]; then
            export PATH="$AGENT8088_HOME/node/bin:$PATH"
            log_success "Managed Node $_ver found"
            _node_ok=true
        fi
    fi

    # Install Node if still needed
    if [ "$_node_ok" = false ]; then
        local _did_install=false
        case "$OS" in
            macos)
                if command -v brew >/dev/null 2>&1; then
                    log_info "Installing Node via Homebrew..."
                    brew install node >/dev/null 2>&1 && _did_install=true || true
                fi
                ;;
            linux)
                local sudo_cmd=""
                [ "$(id -u 2>/dev/null || echo 1000)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo_cmd="sudo"
                case "$DISTRO" in
                    ubuntu|debian)
                        # Ubuntu/Debian ship ancient Node (12.x) in apt - too old
                        # for sandbox-runtime (needs 20.11+). Skip apt and use the
                        # portable tarball fallback below instead of wasting time
                        # on a package that will fail the version check.
                        log_info "Skipping apt nodejs (too old on $DISTRO) - using portable download"
                        ;;
                    fedora)
                        log_info "Installing Node via dnf..."
                        $sudo_cmd dnf install -y nodejs npm >/dev/null 2>&1 && _did_install=true || true
                        ;;
                    arch)
                        log_info "Installing Node via pacman..."
                        $sudo_cmd pacman -S --noconfirm nodejs npm >/dev/null 2>&1 && _did_install=true || true
                        ;;
                esac
                ;;
            android)
                if is_termux; then
                    log_info "Installing Node via pkg..."
                    pkg install -y nodejs >/dev/null 2>&1 && _did_install=true || true
                fi
                ;;
        esac

        # Verify package-manager install worked
        if [ "$_did_install" = true ] && command -v node >/dev/null 2>&1; then
            local _ver
            _ver="$(node --version 2>/dev/null | sed 's/^v//')"
            local _major="${_ver%%.*}"
            if [ -n "$_major" ] && [ "$_major" -ge 20 ]; then
                log_success "Node $_ver installed via package manager"
                _node_ok=true
            else
                log_warn "Installed Node $_ver is still < 20"
                _did_install=false
            fi
        fi

        # Fallback: download a portable Node tarball (no admin needed)
        if [ "$_node_ok" = false ] && [ "$OS" != "android" ]; then
            log_info "Downloading portable Node $NODE_VERSION..."
            local _arch=""
            case "$(uname -m)" in
                x86_64|amd64) _arch="x64" ;;
                aarch64|arm64) _arch="arm64" ;;
                armv7l)       _arch="armv7l" ;;
                # Anything else has no official build. Defaulting to x64 used to
                # download one anyway, which then could not execute.
                *)            _arch="" ;;
            esac
            local _os_tag _ext
            # .tar.gz on both: .tar.xz needs xz-utils, which minimal images
            # (e.g. ubuntu:24.04) do not ship - tar then fails and, under
            # `set -e`, took down the whole installer at an optional stage.
            case "$OS" in
                macos) _os_tag="darwin"; _ext="tar.gz" ;;
                linux) _os_tag="linux";  _ext="tar.gz" ;;
            esac
            local _url="https://nodejs.org/dist/v$NODE_VERSION/node-v$NODE_VERSION-$_os_tag-$_arch.$_ext"
            local _tmp="/tmp/node-v$NODE_VERSION.$$_tarball"
            if [ -z "$_arch" ]; then
                log_warn "No portable Node.js build for CPU architecture $(uname -m)"
                record_skip "Node.js (WhatsApp bridge, sandbox)" "no Node.js build for CPU $(uname -m)" \
                    "install Node 20.11+ with your package manager, then rerun the installer"
            elif _download_file "$_url" "$_tmp" "$T_NODE_DL"; then
                mkdir -p "$AGENT8088_HOME/node"
                # Guarded: Node is optional (WhatsApp bridge only), so a bad
                # tarball or missing decompressor must warn, not abort the run.
                tar -xf "$_tmp" -C "$AGENT8088_HOME/node" --strip-components=1 2>/dev/null || true
                rm -f "$_tmp"
                if [ -x "$AGENT8088_HOME/node/bin/node" ]; then
                    export PATH="$AGENT8088_HOME/node/bin:$PATH"
                    local _ver
                    _ver="$("$AGENT8088_HOME/node/bin/node" --version 2>/dev/null | sed 's/^v//')"
                    log_success "Node $_ver installed to $AGENT8088_HOME/node (portable, user-scoped)"
                    _node_ok=true
                fi
            fi
        fi

        if [ "$_node_ok" = false ]; then
            log_warn "Could not install Node $NODE_VERSION automatically."
            log_info "WhatsApp bridge needs Node 20.11+ - install manually from https://nodejs.org/"
            return 0
        fi
    fi

    NODE_INSTALLED=true

    # --- 2. npm install in the WhatsApp bridge dir ------------------------
    local _bridge_dir="$INSTALL_DIR/src/agent8088/gateway/platforms/whatsapp_bridge"
    if [ ! -f "$_bridge_dir/package.json" ]; then
        log_warn "WhatsApp bridge package.json not found at $_bridge_dir - skipping npm install"
        return 0
    fi
    # The stamp, not the directory, says the install finished: a Ctrl-C'd npm
    # install leaves node_modules behind, half-populated.
    local _bridge_stamp="$_bridge_dir/node_modules/.agent8088-install-stamp" _bridge_inputs
    _bridge_inputs="$(_npm_inputs_fingerprint "$_bridge_dir")"
    if [ -d "$_bridge_dir/node_modules" ] && _stamp_matches "$_bridge_stamp" "$_bridge_inputs"; then
        log_success "WhatsApp bridge node_modules already present"
        WHATSAPP_BRIDGE_READY=true
        return 0
    fi
    [ -d "$_bridge_dir/node_modules" ] && log_info "WhatsApp bridge node_modules is incomplete or out of date - reinstalling"

    log_info "Installing WhatsApp bridge npm dependencies..."
    _npm_rc=0
    run_with_timeout "$T_NPM" npm install --prefix "$_bridge_dir" --no-audit --no-fund \
        >>"$INSTALL_LOG" 2>&1 </dev/null || _npm_rc=$?
    if [ "$_npm_rc" -eq 0 ]; then
        if [ -d "$_bridge_dir/node_modules" ]; then
            WHATSAPP_BRIDGE_READY=true
            _write_stamp "$_bridge_stamp" "$_bridge_inputs"
            log_success "WhatsApp bridge npm dependencies installed"
        else
            log_warn "WhatsApp bridge npm install reported success but node_modules missing"
            record_skip "WhatsApp bridge" "npm reported success but node_modules missing" \
                "npm install --prefix $_bridge_dir"
        fi
    else
        warn_stage "$_npm_rc" "$T_NPM" "WhatsApp bridge npm dependencies" \
            "WhatsApp adapter unavailable" \
            "npm install --prefix $_bridge_dir"
    fi
}

# ----------------------------------------------------------------------------
# Stage 5b2: Embedding model for persistent memory
# ----------------------------------------------------------------------------
# Memory is on by default, and its semantic recall needs an embedding model. This
# pulls it here rather than leaving it to first use, because the failure mode
# otherwise is silent: recall quietly degrades to keyword-only and the user has no
# reason to suspect the store is working at half strength.
#
# nomic-embed-text: 274 MB, 768 dimensions, 8192-token context. Chosen over the
# top-of-leaderboard qwen3-embedding:0.6b (~1.2 GB) because memories are one-line
# facts and short queries, and BM25 carries half the ranking through RRF - paying
# 4x the disk to sharpen a signal that is already cross-checked is the wrong
# trade. See docs/wiki/16-memory.md.
#
# Not fatal if it cannot be pulled: an install that dies because a 274 MB model
# download failed is worse than one that says memory will use keyword search
# until the model is there. The message names the exact command to fix it.
EMBED_MODEL="nomic-embed-text"

install_webui() {
    local _web_dir="$INSTALL_DIR/web"
    if [ ! -f "$_web_dir/package.json" ]; then
        record_skip "Web UI" "web/package.json not found" \
            "rerun the installer from a complete checkout"
        return
    fi
    local _dist_index="$_web_dir/dist/index.html"
    # dist is current when it was built from this exact web/ tree: the tree hash
    # changes with any web source change, and an interrupted build never got a
    # stamp. Without git (no hash), trust an existing build as before.
    local _build_stamp="$_web_dir/dist/.agent8088-build-stamp" _web_tree
    _web_tree="$(git -C "$INSTALL_DIR" rev-parse HEAD:web 2>/dev/null || true)"
    if [ -f "$_dist_index" ] && { [ -z "$_web_tree" ] || _stamp_matches "$_build_stamp" "$_web_tree"; }; then
        log_success "Web UI frontend already built ($_web_dir/dist)"
        return
    fi
    if ! command -v npm >/dev/null 2>&1; then
        record_skip "Web UI" "npm not found (Node 20.11+ required)" \
            "install Node 20.11+ from https://nodejs.org/, then rerun the installer"
        return
    fi
    local _rc=0
    local _modules_stamp="$_web_dir/node_modules/.agent8088-install-stamp" _web_inputs
    _web_inputs="$(_npm_inputs_fingerprint "$_web_dir")"
    if [ ! -d "$_web_dir/node_modules" ] || ! _stamp_matches "$_modules_stamp" "$_web_inputs"; then
        log_info "Installing Web UI npm dependencies..."
        run_with_timeout "$T_NPM" npm install --prefix "$_web_dir" \
            --no-audit --no-fund >>"$INSTALL_LOG" 2>&1 </dev/null || _rc=$?
        if [ "$_rc" -ne 0 ]; then
            warn_stage "$_rc" "$T_NPM" "Web UI npm dependencies" \
                "agent8088 --web unavailable" \
                "cd \"$_web_dir\"; npm install"
            return
        fi
        _write_stamp "$_modules_stamp" "$_web_inputs"
    fi
    if [ -f "$_dist_index" ]; then
        log_info "Rebuilding Web UI frontend (sources changed or the last build did not finish)..."
    else
        log_info "Building Web UI frontend..."
    fi
    _rc=0
    run_with_timeout "$T_NPM" npm run build --prefix "$_web_dir" \
        >>"$INSTALL_LOG" 2>&1 </dev/null || _rc=$?
    if [ "$_rc" -eq 0 ] && [ -f "$_dist_index" ]; then
        [ -n "$_web_tree" ] && _write_stamp "$_build_stamp" "$_web_tree"
        log_success "Web UI frontend built ($_web_dir/dist)"
    else
        warn_stage "$_rc" "$T_NPM" "Web UI build" \
            "agent8088 --web unavailable" \
            "cd \"$_web_dir\"; npm install; npm run build"
    fi
}

find_verified_review_executable() {
    local candidate version
    for candidate in "$1"/node_modules/@alibaba-group/ocr-*/bin/opencodereview*; do
        [ -f "$candidate" ] && [ -x "$candidate" ] || continue
        case "$candidate" in *.cmd|*.ps1|*.bat) continue ;; esac
        version="$(run_with_timeout 15 "$candidate" --version 2>/dev/null)" || continue
        case "$version" in
            "open-code-review v$OPEN_CODE_REVIEW_VERSION "*|"open-code-review $OPEN_CODE_REVIEW_VERSION "*)
                printf '%s\n' "$candidate"; return 0 ;;
        esac
    done
    return 0
}

install_code_review() {
    # Run after install_node_bridge so a fresh machine can use managed Node.
    local prefix="$INSTALL_DIR/code-review" attempt rc=0
    REVIEW_INSTALLED=false
    REVIEW_EXECUTABLE="$(find_verified_review_executable "$prefix")"
    local _review_stamp="$prefix/.agent8088-install-stamp"
    # The pinned version is the delegation contract, so an install of another
    # version -- or one interrupted before its stamp -- is reinstalled.
    if [ -n "$REVIEW_EXECUTABLE" ] && _stamp_matches "$_review_stamp" "$OPEN_CODE_REVIEW_VERSION"; then
        REVIEW_INSTALLED=true
        log_success "Code review engine already installed (skipping)"
        return
    fi
    [ -n "$REVIEW_EXECUTABLE" ] && log_info "Code review engine is not the pinned $OPEN_CODE_REVIEW_VERSION or did not finish installing - reinstalling"
    if ! command -v npm >/dev/null 2>&1; then
        record_skip "code review engine" "npm not found" "install Node.js, then rerun the installer"
        return
    fi
    log_info "Installing code review engine (optional, for /review)..."
    for attempt in 1 2 3; do
        rc=0
        run_logged "$T_PIP" npm install --no-fund --no-audit \
            --prefix "$prefix" "@alibaba-group/open-code-review@$OPEN_CODE_REVIEW_VERSION" || rc=$?
        [ "$rc" -eq 0 ] && break
        [ "$rc" -eq 124 ] && break
        if [ "$attempt" -eq 3 ] || ! grep -qiE 'ENOTFOUND|EAI_AGAIN|ECONNRESET|ETIMEDOUT|ECONNREFUSED|EHOSTUNREACH|could not resolve host' "$LAST_STEP_LOG"; then
            break
        fi
        log_warn "Code review download could not reach its server; retrying ($attempt/3)."
        sleep "$((2 * attempt))"
    done
    REVIEW_EXECUTABLE="$(find_verified_review_executable "$prefix")"
    if [ "$rc" -eq 0 ] && [ -n "$REVIEW_EXECUTABLE" ]; then
        REVIEW_INSTALLED=true
        _write_stamp "$_review_stamp" "$OPEN_CODE_REVIEW_VERSION"
        log_success "Code review engine installed"
    else
        if [ "$rc" -eq 0 ]; then
            rc=1
            echo "The pinned OpenCodeReview executable is missing, cannot run, or reports the wrong version." >> "$LAST_STEP_LOG"
        fi
        show_step_failure
        if grep -qiE 'ENOTFOUND|EAI_AGAIN|could not resolve host' "$LAST_STEP_LOG"; then
            log_warn "DNS lookup failed while downloading code review. Check the named host, DNS, VPN and proxy settings. Docker is not required."
        fi
        warn_stage "$rc" "$T_PIP" "code review engine" \
            "/review and review_code will report the install command instead of running" \
            "npm install --prefix \"$prefix\" @alibaba-group/open-code-review@$OPEN_CODE_REVIEW_VERSION"
    fi
}

# Whether to install Ollama when it is missing: echoes "true" or "false".
#
# Semantic recall needs an embedding model, served by Ollama by default. Ollama
# is ~1 GB and runs as a background service, so it is never installed unasked:
# the prompt defaults to no and an unattended install skips it unless
# --with-ollama or AGENT8088_INSTALL_OLLAMA=1 says otherwise. Same contract as
# install.ps1's Read-OllamaConsent.
resolve_ollama_choice() {
    if [ -n "$OLLAMA_CHOICE" ]; then
        echo "$OLLAMA_CHOICE"
        return
    fi
    case "${AGENT8088_INSTALL_OLLAMA:-}" in
        1|y|yes|true)  echo "true"; return ;;
        0|n|no|false)  echo "false"; return ;;
    esac
    if ! _can_prompt || [ -n "${CI:-}" ]; then
        echo "false"
        return
    fi
    {
        echo ""
        echo "    Memory recall works by keywords. With Ollama it also finds memories by"
        echo "    meaning, using the $EMBED_MODEL embedding model (274 MB)."
        echo "    Ollama is about 1 GB and runs in the background."
        echo "    You can add it later with: agent8088 --embeddings-setup"
    } >&2
    local answer
    answer="$(_read_from_terminal "Install Ollama for semantic recall? [y/N]: ")"
    answer="$(echo "$answer" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    case "$answer" in
        y|yes) echo "true" ;;
        *)     echo "false" ;;
    esac
}

# Ollama's own installer on Linux (asks for sudo itself and sets up a service),
# Homebrew on macOS.
install_ollama() {
    local _rc=0
    log_info "Installing Ollama (about 1 GB)..."
    case "$OS" in
        macos)
            if command -v brew >/dev/null 2>&1; then
                run_with_timeout "$T_OLLAMA_INSTALL" brew install ollama >>"$INSTALL_LOG" 2>&1 </dev/null || _rc=$?
            else
                _rc=1
            fi
            ;;
        linux)
            if command -v curl >/dev/null 2>&1; then
                run_with_timeout_foreground "$T_OLLAMA_INSTALL" sh -c 'curl -fsSL https://ollama.com/install.sh | sh' || _rc=$?
            else
                _rc=1
            fi
            ;;
        *) _rc=1 ;;
    esac
    if command -v ollama >/dev/null 2>&1; then
        log_success "Ollama installed"
        return 0
    fi
    log_warn "Ollama install did not complete (exit $_rc)."
    return 1
}

# Start an installed Ollama that is not running, detached so it outlives the installer.
start_ollama_daemon() {
    if run_with_timeout "$T_OLLAMA_CHECK" ollama list >/dev/null 2>&1; then
        return 0
    fi
    log_info "Ollama is installed but not running - starting it..."
    nohup ollama serve >/dev/null 2>&1 </dev/null &
    local _i=0
    while [ "$_i" -lt 30 ]; do
        if run_with_timeout "$T_OLLAMA_CHECK" ollama list >/dev/null 2>&1; then
            log_success "Ollama started"
            return 0
        fi
        sleep 1
        _i=$((_i + 1))
    done
    return 1
}

install_embedding_model() {
    SEMANTIC_RECALL="off"
    if ! command -v ollama >/dev/null 2>&1; then
        if [ "$(resolve_ollama_choice)" != "true" ]; then
            log_info "Ollama not installed - memory recall will use keyword search."
            record_skip "Semantic recall (Ollama)" "Ollama is not installed (optional)" \
                "agent8088 --embeddings-setup, or rerun with --with-ollama"
            return 0
        fi
        if ! install_ollama; then
            record_skip "Semantic recall (Ollama)" "Ollama install did not complete" \
                "install Ollama from https://ollama.com/download, then: agent8088 --embeddings-setup"
            return 0
        fi
    fi
    if ! start_ollama_daemon; then
        record_skip "Semantic recall (Ollama)" "Ollama is installed but did not start" \
            "start Ollama (or run: ollama serve), then: agent8088 --embeddings-setup"
        return 0
    fi
    # `ollama list` talks to the daemon on :11434. It answers instantly when that
    # daemon is healthy and never when it is wedged, which is why it is guarded at
    # all despite being a local call.
    if run_with_timeout "$T_OLLAMA_CHECK" ollama list 2>/dev/null | grep -q "^${EMBED_MODEL}"; then
        SEMANTIC_RECALL="on"
        log_success "Embedding model $EMBED_MODEL already present"
        return 0
    fi
    log_info "Pulling embedding model $EMBED_MODEL (274 MB, for memory recall)..."
    _pull_rc=0
    run_with_timeout "$T_OLLAMA_PULL" ollama pull "$EMBED_MODEL" >/dev/null 2>&1 || _pull_rc=$?
    if [ "$_pull_rc" -eq 0 ]; then
        SEMANTIC_RECALL="on"
        log_success "Embedding model $EMBED_MODEL installed"
    else
        warn_stage "$_pull_rc" "$T_OLLAMA_PULL" "Embedding model $EMBED_MODEL" \
            "memory recall will use keyword search only" \
            "agent8088 --embeddings-setup"
    fi
}

# ----------------------------------------------------------------------------
# Stage 5c: Native sandbox runtime (Linux/macOS - auto-setup, Option B)
# ----------------------------------------------------------------------------
# install_native_sandbox() (engine.py:3344) needs Node+npm (installed by the
# prior stage), then runs `npm install @anthropic-ai/sandbox-runtime@<ver>`
# and checks for OS helper binaries: bwrap+socat+rg on Linux, rg on macOS
# (sandbox-exec ships with macOS). We install the OS helpers via the distro
# package manager (reusing the sudo_cmd pattern from check_git), then invoke
# `agent8088 --sandbox-setup` which runs engine.install_native_sandbox().
# On Windows this stage is skipped - the sandbox needs an elevated terminal
# (provisions a restricted account + WFP filter) which a user-scoped installer
# cannot guarantee. On Termux the bwrap/socat helpers are unreliable and the
# runtime is not validated there, so we skip it too.
install_native_sandbox() {
    # Only auto-run on fresh installs (not updates)
    [ "$FRESH_INSTALL" = true ] || { log_info "Existing installation updated - skipping sandbox setup"; return 0; }
    # Only Linux/macOS (Windows needs elevation, Termux helpers unreliable)
    case "$OS" in
        linux|macos) ;;
        *) return 0 ;;
    esac
    # Node is a hard prereq for the sandbox runtime
    [ "$NODE_INSTALLED" = true ] || { log_info "Node not available - native sandbox needs Node 20.11+. Skipping."; return 0; }

    local _shim
    _shim="$(get_command_link_dir)/agent8088"
    # The shim may not exist yet (setup_path runs after us). Build the path
    # the engine uses and invoke the venv python directly.
    local _py="$INSTALL_DIR/venv/bin/python"
    if [ ! -x "$_py" ]; then
        log_warn "venv python not found at $_py - skipping sandbox setup"
        record_skip "Native sandbox runtime" "venv python not found" \
            "agent8088 --sandbox-setup"
        return 0
    fi

    # Install OS helper binaries the runtime needs.
    case "$OS" in
        linux)
            local sudo_cmd=""
            [ "$(id -u 2>/dev/null || echo 1000)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo_cmd="sudo"
            # Native execution and its scheduled-task tool require these binaries.
            local _missing=()
            command -v bwrap >/dev/null 2>&1 || _missing+=("bubblewrap")  # Debian/Ubuntu pkg name
            command -v socat >/dev/null 2>&1 || _missing+=("socat")
            command -v rg >/dev/null 2>&1 || _missing+=("ripgrep")
            command -v crontab >/dev/null 2>&1 || _missing+=("crontab")
            if [ "${#_missing[@]}" -gt 0 ]; then
                log_info "Installing sandbox OS helpers: ${_missing[*]}..."
                case "$DISTRO" in
                    ubuntu|debian)
                        # Map package names for apt
                        local _apt_pkgs=()
                        for _pkg in "${_missing[@]}"; do
                            case "$_pkg" in
                                bubblewrap) _apt_pkgs+=("bubblewrap") ;;
                                socat)      _apt_pkgs+=("socat") ;;
                                ripgrep)    _apt_pkgs+=("ripgrep") ;;
                                crontab)    _apt_pkgs+=("cron") ;;
                            esac
                        done
                        _apt_install "$T_PIP" "${_apt_pkgs[@]}" || true
                        ;;
                    fedora)
                        local _dnf_pkgs=()
                        for _pkg in "${_missing[@]}"; do
                            case "$_pkg" in
                                bubblewrap) _dnf_pkgs+=("bubblewrap") ;;
                                socat)      _dnf_pkgs+=("socat") ;;
                                ripgrep)    _dnf_pkgs+=("ripgrep") ;;
                                crontab)    _dnf_pkgs+=("cronie") ;;
                            esac
                        done
                        $sudo_cmd dnf install -y "${_dnf_pkgs[@]}" >/dev/null 2>&1 || true
                        ;;
                    arch)
                        local _pacman_pkgs=()
                        for _pkg in "${_missing[@]}"; do
                            case "$_pkg" in
                                bubblewrap) _pacman_pkgs+=("bubblewrap") ;;
                                socat)      _pacman_pkgs+=("socat") ;;
                                ripgrep)    _pacman_pkgs+=("ripgrep") ;;
                                crontab)    _pacman_pkgs+=("cronie") ;;
                            esac
                        done
                        $sudo_cmd pacman -S --noconfirm "${_pacman_pkgs[@]}" >/dev/null 2>&1 || true
                        ;;
                esac
            fi
            ;;
        macos)
            # engine.py:3001 requires: sandbox-exec (ships with macOS), rg
            if ! command -v rg >/dev/null 2>&1; then
                if command -v brew >/dev/null 2>&1; then
                    log_info "Installing ripgrep via Homebrew..."
                    brew install ripgrep >/dev/null 2>&1 || true
                fi
            fi
            ;;
    esac

    # Invoke the engine's install_native_sandbox() via the CLI flag.
    log_info "Running native sandbox setup..."
    local _sandbox_setup
    if _sandbox_setup=$("$_py" -m agent8088.cli --sandbox-setup 2>&1); then
        SANDBOX_INSTALLED=true
        log_success "Native sandbox runtime installed and verified"
    else
        [ -n "$_sandbox_setup" ] && log_warn "$_sandbox_setup"
        log_warn "Native sandbox setup did not complete - Docker will be used automatically when it is running"
        if userns_restricted; then
            # Ubuntu 23.10+ restricts the unprivileged user namespaces bubblewrap needs, through
            # AppArmor. On Ubuntu 24.04 srt started only with an AppArmor profile for bwrap AND both
            # restriction switches off (either alone was not enough). These are system security
            # settings, so the installer only explains them.
            log_warn "This system restricts unprivileged user namespaces through AppArmor, which the native sandbox (bubblewrap) needs."
            log_info "  To allow them (system security settings, your decision), as root:"
            log_info "    printf '%s\\n' 'abi <abi/4.0>,' 'include <tunables/global>' 'profile agent8088-bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '}' > /etc/apparmor.d/agent8088-bwrap"
            log_info "    apparmor_parser -r /etc/apparmor.d/agent8088-bwrap"
            log_info "    printf '%s\\n' kernel.apparmor_restrict_unprivileged_userns=0 kernel.apparmor_restrict_unprivileged_unconfined=0 > /etc/sysctl.d/60-agent8088-userns.conf"
            log_info "    sysctl --system"
            log_info "  then run: agent8088 --sandbox-setup"
            record_skip "Native sandbox runtime" "unprivileged user namespaces are restricted by AppArmor" \
                "add an AppArmor profile for bwrap and set kernel.apparmor_restrict_unprivileged_userns=0 and kernel.apparmor_restrict_unprivileged_unconfined=0 (commands in the install log), then agent8088 --sandbox-setup   (Docker is used meanwhile when running)"
        else
            record_skip "Native sandbox runtime" "setup did not complete" \
                "agent8088 --sandbox-setup   (Docker is used automatically meanwhile when it is running)"
        fi
    fi
}

# True when the kernel restricts unprivileged user namespaces through AppArmor
# (Ubuntu 23.10 and later), which is what stops bubblewrap.
userns_restricted() {
    [ "$OS" = linux ] || return 1
    [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)" = "1" ] ||
        [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_unconfined 2>/dev/null)" = "1" ]
}

# ----------------------------------------------------------------------------
# Stage 6: Link the command (shim + shell rc PATH edit)
# ----------------------------------------------------------------------------
get_command_link_dir() {
    if [ -n "${AGENT8088_LINK_DIR:-}" ]; then
        echo "$AGENT8088_LINK_DIR"
    elif is_termux && [ -n "${PREFIX:-}" ]; then
        echo "$PREFIX/bin"
    else
        echo "$HOME/.local/bin"
    fi
}

setup_path() {
    local link_dir
    link_dir="$(get_command_link_dir)"
    mkdir -p "$link_dir"

    # Write a shim (not a symlink) so we can unset inherited PYTHONPATH/PYTHONHOME
    # and avoid relying on `realpath` (missing on stock macOS).
    local shim="$link_dir/agent8088"
    cat > "$shim" <<EOF
#!/usr/bin/env bash
unset PYTHONPATH
unset PYTHONHOME
exec "$INSTALL_DIR/venv/bin/python" -m agent8088.cli "\$@"
EOF
    chmod +x "$shim"
    log_success "agent8088 command linked at $shim"

    # Edit shell rc files to add link_dir to PATH if not present.
    # The login shell's files are created when missing (macOS zsh on a clean
    # install has no ~/.zshrc). Another shell's files are only edited when they
    # already exist: someone whose SHELL is zsh but who opens bash in VS Code
    # still gets the command, without the installer inventing dotfiles.
    local rc_files=() other_rc=() bash_login="$HOME/.profile"
    # bash reads only the FIRST of these at login; creating ~/.bash_profile next
    # to an existing ~/.profile would silently stop ~/.profile being read.
    if [ -f "$HOME/.bash_profile" ]; then bash_login="$HOME/.bash_profile"
    elif [ -f "$HOME/.bash_login" ]; then bash_login="$HOME/.bash_login"
    fi
    case "$(basename "${SHELL:-sh}")" in
        zsh)  rc_files=("$HOME/.zshrc" "$HOME/.zprofile")
              other_rc=("$HOME/.bashrc" "$bash_login") ;;
        bash) rc_files=("$HOME/.bashrc" "$bash_login")
              other_rc=("$HOME/.zshrc" "$HOME/.zprofile") ;;
        fish) rc_files=()  # conf.d file below
              other_rc=("$HOME/.bashrc" "$bash_login" "$HOME/.zshrc" "$HOME/.zprofile") ;;
        *)    rc_files=("$HOME/.profile")
              other_rc=("$HOME/.bashrc" "$HOME/.zshrc") ;;
    esac
    local path_line="export PATH=\"$link_dir:\$PATH\""
    for rc in ${rc_files[@]+"${rc_files[@]}"}; do
        [ -f "$rc" ] || touch "$rc"
        if ! grep -qF "$link_dir" "$rc" 2>/dev/null; then
            echo "$path_line" >> "$rc"
            log_info "Added $link_dir to PATH in $rc"
        fi
    done
    for rc in ${other_rc[@]+"${other_rc[@]}"}; do
        [ -f "$rc" ] || continue
        if ! grep -qF "$link_dir" "$rc" 2>/dev/null; then
            echo "$path_line" >> "$rc"
            log_info "Added $link_dir to PATH in $rc"
        fi
    done
    # fish reads none of the files above. A conf.d snippet covers PATH and
    # AGENT8088_CONFIG, is plain to read and remove, and works on fish < 3.2,
    # which has no fish_add_path.
    if command -v fish >/dev/null 2>&1 || [ -d "$HOME/.config/fish" ]; then
        write_fish_config "$link_dir"
    fi

    # Probe whether the command is now resolvable in a fresh login shell.
    # RHEL-family non-login root shells sometimes lose ~/.local/bin.
    if command -v bash >/dev/null 2>&1; then
        if ! bash -lc 'command -v agent8088' >/dev/null 2>&1; then
            if [ "$(id -u)" -eq 0 ] && [ "$OS" = "linux" ]; then
                log_warn "agent8088 not found in fresh login shell — writing PATH guard to ~/.bashrc"
                grep -qF "$link_dir" "$HOME/.bashrc" 2>/dev/null || echo "$path_line" >> "$HOME/.bashrc"
            fi
        fi
    fi
}

FISH_CONF_FILE="$HOME/.config/fish/conf.d/agent8088.fish"
write_fish_config() {
    local _dir="$1"
    if ! mkdir -p "$(dirname "$FISH_CONF_FILE")" 2>/dev/null; then
        log_warn "Could not create $(dirname "$FISH_CONF_FILE") - add $_dir to PATH in fish yourself"
        return 0
    fi
    if {
        echo "# Added by the agent8088 installer"
        echo "if not contains -- \"$_dir\" \$PATH"
        echo "    set -gx PATH \"$_dir\" \$PATH"
        echo "end"
        echo "set -gx AGENT8088_CONFIG \"$AGENT8088_HOME/config.txt\""
    } > "$FISH_CONF_FILE" 2>/dev/null; then
        log_info "Added $_dir to PATH for fish in $FISH_CONF_FILE"
    else
        log_warn "Could not write $FISH_CONF_FILE - add $_dir to PATH in fish yourself"
    fi
}

# ----------------------------------------------------------------------------
# Stage 7: Drop default config
# ----------------------------------------------------------------------------
drop_config() {
    if [ ! -f "$AGENT8088_HOME/config.txt" ]; then
        log_info "Dropping default config.txt to $AGENT8088_HOME/config.txt"
        # The default config.txt ships at src/agent8088/config.txt in the repo.
        # For an editable install (-e), site-packages only has a .pth pointer,
        # so the venv glob misses; the repo source path is the reliable one.
        local src_config="$INSTALL_DIR/venv/lib/python*/site-packages/agent8088/config.txt"
        local found=$(ls $src_config 2>/dev/null | head -1)
        if [ -n "$found" ] && [ -f "$found" ]; then
            cp "$found" "$AGENT8088_HOME/config.txt"
        elif [ -f "$INSTALL_DIR/config.txt" ]; then
            cp "$INSTALL_DIR/config.txt" "$AGENT8088_HOME/config.txt"
        elif [ -f "$INSTALL_DIR/src/agent8088/config.txt" ]; then
            cp "$INSTALL_DIR/src/agent8088/config.txt" "$AGENT8088_HOME/config.txt"
        else
            log_warn "No default config.txt found; you'll need to create one"
            return 0
        fi
        chmod 600 "$AGENT8088_HOME/config.txt"
        CONFIG_CREATED=true
        log_success "Default config.txt copied"
    else
        log_info "config.txt already exists at $AGENT8088_HOME/config.txt — preserving"
        chmod 600 "$AGENT8088_HOME/config.txt"
    fi

    # Point the config at whichever engine actually got installed, including in
    # the preserved-config branch: a stale memory_engine=mem0 with the extra
    # missing degrades to native silently at runtime, which is the one outcome
    # this choice exists to prevent.
    if [ -n "$MEMORY_ENGINE" ]; then
        if set_configured_memory_engine "$AGENT8088_HOME/config.txt" "$MEMORY_ENGINE"; then
            log_success "Memory engine set to $MEMORY_ENGINE"
        else
            log_warn "Could not set memory_engine in $AGENT8088_HOME/config.txt"
        fi
    fi
    if [ "$REVIEW_INSTALLED" = true ] && [ -n "$REVIEW_EXECUTABLE" ]; then
        if set_configured_code_review "$AGENT8088_HOME/config.txt" "$REVIEW_EXECUTABLE"; then
            log_success "Code review enabled with the managed executable"
        fi
    fi

    # Set AGENT8088_CONFIG env var so the engine finds the user config.
    # Persist to shell rc files.
    local config_line="export AGENT8088_CONFIG=\"$AGENT8088_HOME/config.txt\""
    for rc in "$HOME/.zshrc" "$HOME/.zprofile" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
        [ -f "$rc" ] || continue
        if ! grep -qF "AGENT8088_CONFIG" "$rc" 2>/dev/null; then
            echo "$config_line" >> "$rc"
        fi
    done
    export AGENT8088_CONFIG="$AGENT8088_HOME/config.txt"
}

# ----------------------------------------------------------------------------
# Stage 9: Verify + finish
# ----------------------------------------------------------------------------
# Which agent8088 a NEW terminal will run, and the one on the current PATH.
# Warns when either is not the shim just written: a pip-installed or older copy
# earlier in PATH otherwise runs instead, and every fix the user tries lands in
# the copy that is not being used.
check_command_shadowing() {
    local _shim="$1" _link_dir="$2" _login="" _current="" _p
    _current="$(command -v agent8088 2>/dev/null || true)"
    case "$(basename "${SHELL:-}")" in
        bash|zsh|sh|dash|ksh|fish)
            if [ -x "${SHELL:-}" ]; then
                _login="$(run_with_timeout 15 "$SHELL" -lc 'command -v agent8088' </dev/null 2>/dev/null | tail -n 1 || true)"
            fi
            ;;
    esac
    for _p in "$_login" "$_current"; do
        [ -n "$_p" ] || continue
        [ "$_p" = "$_shim" ] && continue
        [ -e "$_p" ] && [ "$_p" -ef "$_shim" ] && continue
        log_warn "Another agent8088 at $_p will run instead of $_shim."
        log_info "  Remove it, or put $_link_dir first in PATH."
        return 0
    done
    return 0
}

verify_install() {
    log_info "Verifying install..."
    local link_dir shim _ready=false _version=""
    link_dir="$(get_command_link_dir)"
    shim="$link_dir/agent8088"
    # Actually run it: a shim that exists but cannot import the package used to
    # print "Done. Run agent8088 to start." anyway.
    if [ -x "$shim" ]; then
        if run_logged 120 "$shim" --version; then
            _ready=true
            _version="$(tail -n 1 "$LAST_STEP_LOG" 2>/dev/null)"
        fi
    fi
    if [ "$_ready" = true ]; then
        log_success "agent8088 is ready${_version:+ ($_version)}"
    else
        echo ""
        log_error "agent8088 was installed but does not start."
        if [ -x "$shim" ]; then
            show_step_failure
        else
            log_error "The command shim is missing: $shim"
        fi
        log_info "See the error directly:  \"$INSTALL_DIR/venv/bin/python\" -m agent8088.cli --version"
        log_info "Fix: re-run the installer: $INSTALL_CMD"
        log_info "If that fails too, rebuild the environment: rm -rf \"$INSTALL_DIR/venv\", then re-run."
    fi
    check_command_shadowing "$shim" "$link_dir"
    echo ""
    if [ "$_ready" = true ]; then
        echo -e "\033[0;32mDone.\033[0m  Run \033[1magent8088\033[0m to start."
    else
        echo -e "\033[0;31mInstall incomplete:\033[0m agent8088 does not start (see above)."
    fi
    echo "  Config: $AGENT8088_HOME/config.txt"
    # Readiness summary - reflects what actually installed, not static text.
    if [ "$GATEWAY_EXTRAS_INSTALLED" = true ]; then
        echo "  Adapters: Slack/Discord/Telegram/WhatsApp (Python deps installed)"
    else
        echo "  Adapters: gateway extras not installed (run: uv pip install -e \".[gateway]\")"
    fi
    if [ "$SEARCH_EXTRAS_INSTALLED" = true ]; then
        echo "  Search:   keyless ddgs backend installed"
    else
        echo "  Search:   ddgs unavailable - configure SearXNG or an API-key backend"
    fi
    if [ "$CHROMIUM_INSTALLED" = true ]; then
        echo "  Browser:  Chromium installed (browse_page ready)"
    else
        echo "  Browser:  Chromium missing (browse_page will show install instructions)"
    fi
    if [ "$OCR_INSTALLED" = true ]; then
        echo "  OCR:      ready (models without vision can read attached images)"
    else
        echo "  OCR:      unavailable - attached images need a vision-capable model"
    fi
    if [ "$REVIEW_INSTALLED" = true ]; then
        echo "  Review:   code review engine ready (/review)"
    else
        echo "  Review:   code review engine not installed (/review will say how)"
    fi

    if [ "$MEM0_INSTALLED" = true ]; then
        echo "  Memory:   mem0 (Qdrant vector store; /memory engine native to switch)"
    else
        echo "  Memory:   native SQLite (rerun with --memory mem0 to add the mem0 engine)"
    fi
    if [ "$SEMANTIC_RECALL" = on ]; then
        echo "  Recall:   keywords + meaning ($EMBED_MODEL on Ollama)"
    elif [ "$SEMANTIC_RECALL" = off ]; then
        echo "  Recall:   keywords only (agent8088 --embeddings-setup adds Ollama for meaning)"
    fi
    if [ "$LIBREOFFICE_INSTALLED" = true ]; then
        echo "  Office:   LibreOffice ready (docx/pptx/xlsx conversion)"
    else
        echo "  Office:   LibreOffice not installed (add it with: agent8088 --libreoffice-setup)"
    fi
    if [ "$REPOSITORY_INSTALLED" = true ]; then
        echo "  Repos:    repository_read ready (bounded repository overviews)"
    else
        echo "  Repos:    repository_read unavailable - install the [repository] extra"
    fi
    if [ "$WHATSAPP_BRIDGE_READY" = true ]; then
        echo "  WhatsApp: Node bridge ready (run 'node bridge.js --pair' to pair)"
    elif [ "$NODE_INSTALLED" = true ]; then
        echo "  WhatsApp: Node installed but bridge npm deps missing"
    else
        echo "  WhatsApp: needs Node 20.11+ (install from https://nodejs.org/)"
    fi
    if [ "$SANDBOX_INSTALLED" = true ]; then
        echo "  Sandbox:  native runtime installed"
    else
        echo "  Sandbox:  Docker fallback is automatic when Docker is running"
        echo "            (package registries only; Agent8088 does not start Docker itself)"
        echo "            Native setup: agent8088 --sandbox-setup"
    fi
    echo "  Update: curl -fsSL --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/palindrome-rl/AGENT8088/$BRANCH/install.sh | AGENT8088_BRANCH=$BRANCH bash"
    [ "$INSTALL_LOG" != "/dev/null" ] && echo "  Log:    $INSTALL_LOG"
    echo ""
    case ":$PATH:" in
        *":$link_dir:"*) ;;
        *)
            echo "New terminals will find agent8088. To use it in THIS terminal now, run:"
            if [ "$(basename "${SHELL:-}")" = "fish" ]; then
                echo "  set -gx PATH \"$link_dir\" \$PATH"
            else
                echo "  export PATH=\"$link_dir:\$PATH\""
            fi
            ;;
    esac
    [ "$_ready" = true ] && echo "Start agent8088, then enter /doctor to check your setup."
    # Last, so it is the final thing on screen: per-stage warnings scrolled out of
    # view minutes ago on a multi-minute install, which is how a failed WhatsApp
    # bridge got reported and still went unnoticed.
    write_install_state
    print_skipped_summary
    [ "$_ready" = true ]
}

run_agent8088_command() {
    if [ "$IS_INTERACTIVE" = false ] && (: </dev/tty) 2>/dev/null; then
        "$@" < /dev/tty
    else
        "$@"
    fi
}

# Runs on EVERY invocation, not only on a fresh install.
#
# The removed gate was `FRESH_INSTALL != true && CONFIG_CREATED != true`, which
# skipped setup on any re-run over an existing install that already had a config.
# That is exactly the run where setup matters most: when an optional stage fails the
# core agent still installs, so the user re-runs the installer -- and got no prompt
# for working directory, model or web search, and no hint that `agent8088 --setup`
# is the thing to run.
#
# Two gates remain, and both are there because the prompt is physically impossible,
# not because it is unwanted:
#   --skip-setup   an explicit request, honoured
#   no /dev/tty    nothing to read from; the message names the manual command
run_initial_setup() {
    if [ "$SKIP_SETUP" = true ]; then
        log_info "Skipping setup (--skip-setup)"
        log_info "Configure later with: agent8088 --setup"
        return 0
    fi
    if [ "$IS_INTERACTIVE" = false ] && ! (: </dev/tty) 2>/dev/null; then
        log_info "No TTY detected — skipping setup"
        log_info "Run agent8088 --setup later to configure your model."
        return 0
    fi

    # Prefer the shim, fall back to the venv interpreter. setup_path runs before us,
    # but a PATH-link directory that is not writable leaves no shim -- and skipping
    # setup because a symlink is missing, when the module is right there and
    # importable, is the wrong trade.
    local shim="$(get_command_link_dir)/agent8088"
    local venv_py="$INSTALL_DIR/venv/bin/python"
    local setup_cmd=()
    if [ -x "$shim" ]; then
        setup_cmd=("$shim" --setup)
    elif [ -x "$venv_py" ]; then
        log_warn "agent8088 shim not found; running setup via the venv interpreter"
        setup_cmd=("$venv_py" -m agent8088.cli --setup)
    else
        log_warn "agent8088 is not runnable yet; run agent8088 --setup later."
        record_skip "First-run setup" "agent8088 not runnable" "agent8088 --setup"
        return 0
    fi

    log_info "Starting setup..."
    if run_agent8088_command "${setup_cmd[@]}"; then
        INITIAL_SETUP_RAN=true
    else
        # Recorded, not just warned: on a multi-minute install this line scrolls out
        # of view, which is how a skipped setup went unnoticed.
        log_warn "Setup did not complete; run agent8088 --setup later."
        record_skip "First-run setup" "did not complete" "agent8088 --setup"
    fi
}

launch_initial_agent() {
    [ "$FRESH_INSTALL" = true ] || return 0
    [ "$INITIAL_SETUP_RAN" = true ] || return 0

    local shim="$(get_command_link_dir)/agent8088"
    echo ""
    log_info "Starting Agent8088..."
    run_agent8088_command "$shim"
}

# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
main() {
    print_banner
    # Before anything is written into $HOME: under sudo that is the wrong home.
    check_invoking_user
    acquire_install_lock
    init_install_log
    install_traps

    _enter_stage "OS detection";                 detect_os
    _enter_stage "pre-flight checks"
    if ! check_disk_space; then _INSTALL_STOP_REPORTED=true; exit 1; fi
    check_connectivity
    _enter_stage "uv setup";                     install_uv
    _enter_stage "Python setup";                 check_python
    _enter_stage "Git setup";                    check_git
    _enter_stage "repository download";          clone_repo
    _enter_stage "Python package install";       install_deps
    _enter_stage "Node.js / WhatsApp bridge";    install_node_bridge
    _enter_stage "Web UI build";                 install_webui
    _enter_stage "code review engine";           install_code_review
    _enter_stage "embedding model";              install_embedding_model
    _enter_stage "native sandbox";               install_native_sandbox
    _enter_stage "command link";                 setup_path
    _enter_stage "config";                       drop_config
    # The install itself is done. Ctrl-C in the setup wizard or the agent is the
    # user leaving it, not an interrupted install, so drop the INT/TERM report
    # (the EXIT trap still releases the lock).
    trap - INT TERM
    _enter_stage "first-run setup";              run_initial_setup
    _enter_stage "verification"
    if ! verify_install; then _INSTALL_STOP_REPORTED=true; exit 1; fi
    STAGE=""
    release_install_lock
    launch_initial_agent
}

main "$@"
