"""`agent8088 --embeddings-setup`: make semantic memory recall work on this machine.

Memory ranks recall by keywords (BM25) and, when an embedding model answers, by
meaning too. The default embedding model is nomic-embed-text served by a local
Ollama. A fresh install had three ways to end up keyword-only:

- Ollama installed but its daemon not running. The installer's `ollama pull`
  failed and the runtime warning pointed at `--memory-setup`, which installs
  the mem0 backend and does not touch embeddings.
- Ollama not installed. Recall stayed keyword-only and nothing said so.
- Ollama running without the model pulled.

This module fixes each one in order: start an installed Ollama, offer to
install it when it is missing (never without a yes), then pull the model.
Nothing here is required for the agent to work, so every failure ends with
the exact command that would fix it rather than an exception.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from agent8088 import local_models

OLLAMA_DOWNLOAD_URL = "https://ollama.com/download"
# Seconds to wait for a freshly started daemon to answer. It is usually up in
# one or two; a cold start on a slow disk can take longer.
START_WAIT_SECONDS = 30
INSTALL_TIMEOUT_SECONDS = 1800
PULL_TIMEOUT_SECONDS = 1800

_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def ollama_executable() -> str | None:
    """Path to the ollama binary, including the usual install places PATH may not
    list yet (a winget install does not update the PATH of a running shell)."""
    found = shutil.which("ollama")
    if found:
        return found
    candidates = [Path("/usr/local/bin/ollama"), Path("/usr/bin/ollama"),
                  Path("/opt/homebrew/bin/ollama"),
                  Path("/Applications/Ollama.app/Contents/Resources/ollama")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.insert(0, Path(local) / "Programs" / "Ollama" / "ollama.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def is_local(host: str) -> bool:
    return (urlparse(host).hostname or "").lower() in _LOOPBACK


def daemon_up(host: str, timeout: float = 3.0) -> bool:
    try:
        local_models._ollama_request("/api/tags", host=host, timeout=timeout)
        return True
    except (local_models.OllamaError, OSError, ValueError):
        return False


def model_present(model: str, host: str) -> bool:
    try:
        installed = local_models.list_installed_models(host)
    except (local_models.OllamaError, OSError, ValueError):
        return False
    names = {str(m.get("name") or m.get("model") or "") for m in installed}
    return model in names or f"{model}:latest" in names


def start_daemon(executable: str, host: str = "") -> None:
    """Start `ollama serve` in the background, detached from this process so it
    keeps running after agent8088 exits and never holds this terminal.

    It listens where memory will ask: a configured local host on another port
    is passed on as OLLAMA_HOST, which is how `ollama serve` picks its address.
    """
    env = dict(os.environ)
    parsed = urlparse(host) if host else None
    if parsed and parsed.hostname and parsed.port:
        env["OLLAMA_HOST"] = f"{parsed.hostname}:{parsed.port}"
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL, "close_fds": True, "env": env}
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([executable, "serve"], **kwargs)


def wait_for_daemon(host: str, seconds: float = START_WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if daemon_up(host, timeout=2.0):
            return True
        time.sleep(1.0)
    return daemon_up(host, timeout=2.0)


def install_command() -> list[str] | None:
    """The command that installs Ollama here, or None when there is no supported way."""
    if sys.platform == "win32":
        if shutil.which("winget"):
            return ["winget", "install", "--id", "Ollama.Ollama", "--exact", "--source", "winget",
                    "--accept-package-agreements", "--accept-source-agreements"]
        return None
    if sys.platform == "darwin":
        return ["brew", "install", "ollama"] if shutil.which("brew") else None
    if shutil.which("curl") and shutil.which("sh"):
        # Ollama's own Linux installer: it asks for sudo itself and sets up a service.
        return ["sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"]
    return None


def _ask_yes(question: str, ask) -> bool:
    try:
        answer = ask(f"{question} [y/N] ")
    except (EOFError, KeyboardInterrupt):
        return False
    return str(answer or "").strip().lower() in ("y", "yes")


def run(model: str, host: str, *, install: bool | None = None, ask=input,
        out=print, interactive: bool | None = None) -> int:
    """Start, install (with consent) and pull so `model` answers at `host`.

    `install`: True installs Ollama when missing without asking, False never
    installs, None asks when there is a terminal and declines when there is not.
    Returns 0 when the model is available afterwards, 1 otherwise.
    """
    if interactive is None:
        interactive = sys.stdin.isatty()
    fix_later = "agent8088 --embeddings-setup"

    if not daemon_up(host):
        if not is_local(host):
            out(f"Ollama at {host} is not answering. Start it on that machine, then run {fix_later}.")
            return 1
        executable = ollama_executable()
        if executable is None:
            out("Ollama is not installed. Memory recall works without it, by keywords only;")
            out(f"with it, recall also finds memories by meaning ({model}, about 274 MB,")
            out("plus Ollama itself, about 1 GB, which runs as a background service).")
            command = install_command()
            if command is None:
                out(f"Install Ollama from {OLLAMA_DOWNLOAD_URL}, then run {fix_later}.")
                return 1
            if install is None:
                install = interactive and _ask_yes("Install Ollama now?", ask)
            if not install:
                out(f"Skipped. To turn semantic recall on later: {fix_later}")
                return 1
            out(f"Installing Ollama: {' '.join(command)}")
            try:
                subprocess.run(command, timeout=INSTALL_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired) as exc:
                out(f"Ollama install failed: {exc}")
            executable = ollama_executable()
            if executable is None:
                out(f"Ollama was not found after the install. Install it from {OLLAMA_DOWNLOAD_URL}, "
                    f"then run {fix_later}.")
                return 1
            out(f"Ollama installed: {executable}")
        # An installer may already have started it (the Windows and Linux ones do).
        if not daemon_up(host):
            out("Starting Ollama in the background (ollama serve)...")
            try:
                start_daemon(executable, host)
            except OSError as exc:
                out(f"Could not start Ollama: {exc}. Run `ollama serve` in a terminal, then {fix_later}.")
                return 1
            if not wait_for_daemon(host):
                out(f"Ollama did not answer at {host} within {START_WAIT_SECONDS}s. "
                    f"Run `ollama serve` in a terminal, then {fix_later}.")
                return 1
        out(f"Ollama is running at {host}.")

    if model_present(model, host):
        out(f"Semantic recall is on: {model} is available.")
        return 0
    out(f"Pulling the embedding model {model} (about 274 MB)...")
    try:
        status = local_models.pull_model(model, host=host, timeout=PULL_TIMEOUT_SECONDS)
    except (local_models.OllamaError, OSError) as exc:
        out(f"Pull failed: {exc}. Retry with: ollama pull {model}")
        return 1
    if not model_present(model, host):
        out(f"The pull ended ({status}) but {model} is not listed. Retry with: ollama pull {model}")
        return 1
    out(f"Semantic recall is on: {model} is available.")
    return 0
