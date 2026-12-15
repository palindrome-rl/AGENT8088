"""Locate the Agent8088 engine, home dirs, and desktop-app state."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DESKTOP_HOME = Path(os.environ.get("AGENT8088_DESKTOP_HOME", "~/.agent8088-desktop")).expanduser()
STATE_FILE = DESKTOP_HOME / "state.json"
LOG_FILE = DESKTOP_HOME / "desktop.log"


def set_home(path) -> None:
    """Re-point the desktop home (state/logs). Used by the --home CLI flag,
    which is more reliable than env-var inheritance across launchers."""
    global DESKTOP_HOME, STATE_FILE, LOG_FILE
    DESKTOP_HOME = Path(path).expanduser()
    STATE_FILE = DESKTOP_HOME / "state.json"
    LOG_FILE = DESKTOP_HOME / "desktop.log"
DEFAULT_WORKSPACE = Path("~/Agent8088Workspace").expanduser()
AGENT_HOME = Path("~/.agent8088").expanduser()
AGENT_REPO = "https://github.com/palindrome-rl/AGENT8088.git"


def log(msg: str) -> None:
    """Append to desktop.log and echo to the console. Never raises: a log line
    must not be able to break the request or shutdown it describes."""
    try:
        DESKTOP_HOME.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(msg.rstrip() + "\n")
    except OSError:
        pass
    line = f"[agent8088-desktop] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # A Windows console in a legacy code page cannot show every path.
        try:
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        except Exception:  # noqa: BLE001
            pass
    except (OSError, ValueError):
        pass  # no console (windowed build) or a closed stream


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
        # Same two steps the engine uses for its own key store: grant this
        # user Modify first, then cut the inherited entries.
        for acl in (["/grant:r", f"*{match.group(0)}:(M)"], ["/inheritance:r"]):
            done = subprocess.run([str(icacls) if icacls.exists() else "icacls", str(path), *acl],
                                  capture_output=True, text=True, timeout=10, creationflags=flags)
            if done.returncode != 0:
                # Never cut the inherited entries unless our own grant is in
                # place: the file would end up readable by no one.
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
# finding the Agent8088 engine (docs/CONTRACT-V4-SECURE.md, section E)
# --------------------------------------------------------------------------

ENGINE_ENV = "AGENT8088_BRIDGE_ENGINE"
_EXE_NAMES = ("agent8088.exe", "agent8088") if os.name == "nt" else ("agent8088", "agent8088.exe")
_VENV_DIRS = (".venv", "venv")
_BIN_DIRS = ("Scripts", "bin")


@dataclass
class EngineLocation:
    exe: str | None = None     # the executable, when found
    how: str = ""              # config | env | beside | path | known
    path: str = ""             # the folder (or executable) it was found from
    error: str = ""            # why a configured location was not usable

    @property
    def found(self) -> bool:
        return self.exe is not None


def _is_engine_file(path: Path) -> bool:
    try:
        return path.is_file() and path.name.lower() in ("agent8088", "agent8088.exe")
    except OSError:
        return False


def engine_in_folder(folder: Path) -> Path | None:
    """The agent8088 executable inside an install folder, or None.
    Looked for in: the folder itself, its Scripts/bin, and its .venv/venv."""
    folder = Path(folder)
    spots = [folder]
    spots += [folder / b for b in _BIN_DIRS]
    spots += [folder / v / b for v in _VENV_DIRS for b in _BIN_DIRS]
    for spot in spots:
        for name in _EXE_NAMES:
            candidate = spot / name
            if _is_engine_file(candidate):
                return candidate
    return None


def validate_engine_path(raw) -> tuple[Path | None, str]:
    """(executable, "") for a folder or executable that is an Agent8088
    install, else (None, a reason a person can act on)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "enter the folder where Agent8088 is installed"
    text = raw.strip().strip('"').strip()
    if "\x00" in text:
        return None, "that is not a valid path"
    try:
        path = Path(os.path.expandvars(text)).expanduser()
        if not path.is_absolute():
            return None, "enter the full path of the folder (for example D:\\agent8088)"
        if not path.exists():
            return None, f"this folder does not exist: {path}"
        if path.is_file():
            if _is_engine_file(path):
                return path, ""
            return None, (f"{path.name} is not the Agent8088 program: choose the Agent8088 "
                          "folder, or the file agent8088.exe inside it")
        found = engine_in_folder(path)
    except (OSError, ValueError) as e:
        return None, f"that path could not be read: {e}"
    if found is None:
        return None, ("Agent8088 was not found in this folder: expected agent8088.exe in "
                      f"{path}, in its Scripts folder, or in .venv\\Scripts (venv\\Scripts) inside it")
    return found, ""


def _known_locations() -> list[Path]:
    spots = [AGENT_HOME / "venv", AGENT_HOME, Path("~/.local/bin").expanduser(),
             Path("~/agent8088").expanduser(),
             # where installers/install.ps1 and install.sh of the desktop app put the engine
             DESKTOP_HOME / "venv", Path("~/.agent8088-desktop/venv").expanduser()]
    for variable in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        base = os.environ.get(variable)
        if base:
            spots.append(Path(base) / "agent8088")
            spots.append(Path(base) / "Programs" / "agent8088")
    return spots


def find_engine() -> EngineLocation:
    """Find the agent8088 CLI in the documented order. Never scans a drive."""
    problem = ""
    configured = load_state().get("engine_path")
    if isinstance(configured, str) and configured.strip():
        exe, reason = validate_engine_path(configured)
        if exe is not None:
            return EngineLocation(str(exe), "config", configured.strip())
        problem = f"the saved Agent8088 location is no longer valid ({reason})"
    from_env = os.environ.get(ENGINE_ENV, "").strip()
    if from_env:
        exe, reason = validate_engine_path(from_env)
        if exe is not None:
            return EngineLocation(str(exe), "env", from_env, problem)
        problem = problem or f"{ENGINE_ENV} does not point at Agent8088 ({reason})"
    try:
        beside = Path(sys.executable).parent
        for name in _EXE_NAMES:
            if _is_engine_file(beside / name):
                return EngineLocation(str(beside / name), "beside", str(beside), problem)
    except (OSError, ValueError):
        pass
    try:
        here = Path(__file__).resolve().parent
        for folder in (here, *here.parents):
            for venv in _VENV_DIRS:
                for bin_dir in _BIN_DIRS:
                    for name in _EXE_NAMES:
                        candidate = folder / venv / bin_dir / name
                        if _is_engine_file(candidate):
                            return EngineLocation(str(candidate), "beside", str(folder), problem)
    except (OSError, ValueError):
        pass
    on_path = shutil.which("agent8088")
    if on_path:
        return EngineLocation(on_path, "path", str(Path(on_path).parent), problem)
    for spot in _known_locations():
        try:
            found = engine_in_folder(spot)
        except OSError:
            found = None
        if found is not None:
            return EngineLocation(str(found), "known", str(spot), problem)
    return EngineLocation(None, "", "", problem or
                          "Agent8088 was not found: set its folder on the pairing page")


def find_agent_executable() -> str | None:
    """Find the agent8088 CLI (see find_engine for the order)."""
    return find_engine().exe


def agent_version(exe: str) -> str | None:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
        return (out.stdout or out.stderr).strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def node_available() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15)
        return out.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def workspace_dir() -> Path:
    ws = load_state().get("workspace")
    return Path(ws).expanduser() if ws else DEFAULT_WORKSPACE


def is_onboarded() -> bool:
    state = load_state()
    if not state.get("onboarded"):
        return False
    ws = workspace_dir()
    return (ws / "config.txt").exists()
