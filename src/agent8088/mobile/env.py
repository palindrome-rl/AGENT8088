"""Where the mobile bridge keeps its state, how it logs, and which engine it runs.

The bridge runs inside an Agent8088 install, so the engine is always the one it
ships with. Its state (certificate, paired devices, extra agents, logs) lives
in one folder, chosen in this order:

1. ``AGENT8088_MOBILE_HOME`` (or the ``--mobile-home`` option)
2. the folder of the standalone desktop bridge (``AGENT8088_DESKTOP_HOME``, else
   ``~/.agent8088-desktop``) when it holds a bridge certificate, so phones that
   paired with it keep working without pairing again
3. ``<engine data folder>/mobile``
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_logger = logging.getLogger("agent8088.mobile")

CERT_FILE = "bridge-cert.pem"


def engine_data_dir() -> Path:
    """The engine's own data folder (same rule as the engine's _agent_data_dir)."""
    if os.environ.get("AGENT8088_HOME"):
        return Path(os.environ["AGENT8088_HOME"]).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "agent8088"
    return Path.home() / ".agent8088"


def _choose_home() -> Path:
    explicit = os.environ.get("AGENT8088_MOBILE_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    standalone = Path(os.environ.get("AGENT8088_DESKTOP_HOME", "~/.agent8088-desktop")).expanduser()
    if (standalone / CERT_FILE).is_file():
        return standalone
    return engine_data_dir() / "mobile"


# Kept under the bridge's original name: every module refers to env.DESKTOP_HOME.
DESKTOP_HOME = _choose_home()
STATE_FILE = DESKTOP_HOME / "state.json"
LOG_FILE = DESKTOP_HOME / "mobile.log"


def set_home(path) -> None:
    """Re-point the bridge's state folder (the --mobile-home option)."""
    global DESKTOP_HOME, STATE_FILE, LOG_FILE
    DESKTOP_HOME = Path(path).expanduser()
    STATE_FILE = DESKTOP_HOME / "state.json"
    LOG_FILE = DESKTOP_HOME / "mobile.log"


def log(msg: str) -> None:
    """Append to mobile.log and echo to the console. Never raises: a log line
    must not be able to break the request or shutdown it describes."""
    try:
        DESKTOP_HOME.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except OSError:
        pass
    _logger.info(msg)
    line = f"[mobile] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # A Windows console in a legacy code page cannot show every path.
        try:
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        except Exception:  # noqa: BLE001
            pass
    except (OSError, ValueError):
        pass  # no console, or a closed stream


_state_lock = threading.RLock()
_SECRET_QUERY = re.compile(r"([?&](?:token|k)=)[^&\s\"']*", re.I)


def scrub(text: str) -> str:
    """Remove `token=` / `k=` query values from text that is about to be logged."""
    return _SECRET_QUERY.sub(r"\1<hidden>", str(text))


def write_text_atomic(path: Path, text: str, private: bool = False) -> None:
    """Write UTF-8 text via a temporary file, so a reader never sees half a file.
    Bytes are written as given: no newline translation on Windows. With
    `private`, the file is created readable by this user only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        if private:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
            descriptor = os.open(temporary, flags, 0o600)
            with os.fdopen(descriptor, "wb") as out:
                out.write(text.encode("utf-8"))
            protect_private_file(temporary)
        else:
            temporary.write_bytes(text.encode("utf-8"))
        for attempt in range(8):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows refuses while another process (an engine reading its
                # config) has the target open; that lasts milliseconds.
                if attempt == 7:
                    raise
                time.sleep(0.15)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def protect_private_file(path: Path) -> None:
    """Best effort: make a file readable by this user only."""
    try:
        if os.name != "nt":
            os.chmod(path, 0o600)
            return
        system32 = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        who = subprocess.run([str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
                             capture_output=True, text=True, timeout=10, creationflags=flags)
        match = re.search(r"S-\d(?:-\d+)+", who.stdout or "")
        if who.returncode or not match:
            return
        icacls = system32 / "icacls.exe"
        # Grant this user Modify first, then cut the inherited entries; never
        # cut them unless the grant is in place, or no one could read the file.
        for acl in (["/grant:r", f"*{match.group(0)}:(M)"], ["/inheritance:r"]):
            done = subprocess.run([str(icacls) if icacls.exists() else "icacls", str(path), *acl],
                                  capture_output=True, text=True, timeout=10, creationflags=flags)
            if done.returncode != 0:
                return
    except Exception:  # noqa: BLE001 - protection is an extra, never a reason to fail
        pass


def load_state() -> dict:
    try:
        # utf-8-sig: tolerate a BOM from Windows tools that write one
        data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(update: dict) -> dict:
    """Merge `update` into state.json (a value of None removes the key).
    Serialised across threads and written atomically."""
    with _state_lock:
        state = load_state()
        for key, value in update.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        write_text_atomic(STATE_FILE, json.dumps(state, indent=2), private=True)
        return state


def change_state(mutate) -> dict:
    """Read-modify-write of state.json under the state lock: `mutate(state)`
    edits the dict in place."""
    with _state_lock:
        state = load_state()
        mutate(state)
        write_text_atomic(STATE_FILE, json.dumps(state, indent=2), private=True)
        return state


# --------------------------------------------------------------------------
# The engine: always the Agent8088 this bridge is part of
# --------------------------------------------------------------------------

@dataclass
class EngineLocation:
    exe: str | None = None     # the agent8088 launcher
    how: str = ""              # "bundled"
    path: str = ""             # the folder it is in
    error: str = ""

    @property
    def found(self) -> bool:
        return self.exe is not None


def find_agent_executable() -> str | None:
    """The agent8088 launcher of this install: next to the running Python, else on PATH."""
    names = ("agent8088.exe", "agent8088") if os.name == "nt" else ("agent8088",)
    folder = Path(sys.executable).parent
    for name in names:
        candidate = folder / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which("agent8088")


def find_engine() -> EngineLocation:
    exe = find_agent_executable()
    if exe is None:
        return EngineLocation(None, "", "", "the agent8088 launcher was not found next to this Python")
    return EngineLocation(exe, "bundled", str(Path(exe).parent))


def validate_engine_path(raw) -> tuple[Path | None, str]:
    """The engine is the one this bridge ships with; it cannot be pointed elsewhere."""
    return None, "the mobile bridge always uses the Agent8088 it is part of"


def agent_version(exe: str | None = None) -> str:
    from agent8088 import __version__
    return f"agent8088 {__version__}"


def workspace_dir() -> Path:
    """The default agent's working folder: where `agent8088 --mobile` was started."""
    return Path.cwd()
