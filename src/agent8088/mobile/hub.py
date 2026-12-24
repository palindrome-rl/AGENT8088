"""Several agents on one computer.

The hub keeps a registry of agents (`agents.json` in the bridge home) and owns
one Agent8088 engine process per agent. The engine itself is unchanged: every
agent is simply its own `agent8088 --web` process with its own workspace
(config.txt, key store, tasks) and its own AGENT8088_HOME (chats, memory, logs).

    agents.json                       registry
    agents/<id>/workspace/config.txt  copy of the default agent's config + overrides
    agents/<id>/workspace/.env        optional copy of the default agent's key store
    agents/<id>/home/                 AGENT8088_HOME of that engine
    agents/<id>/system.md             base prompt + "## Persona" (only with a persona)
    agents/<id>/engine.log            that engine's output
    agents/.trash/                    deleted agents (moved, never erased)

The default agent `main` is the engine `agent8088 --mobile` starts: the
folder it was started in and the user's normal engine home.

The wire contract (what the phone sends and receives) is docs/mobile/CONTRACT.md;
pairing, device keys and /hub/sync are in docs/mobile/CONTRACT-V4-SECURE.md.
"""
from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

from . import __version__, env, netinfo
from .server import AgentServer, ephemeral_port

DEFAULT_ID = "main"
DEFAULT_NAME = "Agent8088"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROVIDER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STORED_MODES = ("readonly", "full-auto")           # can be an agent's saved default
LIVE_MODES = ("readonly", "full-auto", "plan-only")  # can be set on a running engine
MAX_NAME = 60
MAX_PERSONA = 8000
MAX_MODEL = 200
START_WAIT = 90.0          # how long a proxied request waits for an engine to come up
MAX_START_WAIT = 120.0     # cap for POST /hub/agents/<id>/start?wait=
BACKGROUND_START_WAIT = 180.0
PERSONA_HEADING = "\n\n## Persona\n"
# The engine cuts its prompt at this heading and re-appends a fresh block, so a
# persona that contains it would silently drop everything after it.
_ENGINE_RUNTIME_HEADING = "## Runtime Context"
# Settings that must not be shared between two engines.
_NEVER_INHERIT = ("task_db_path",)
# Settings whose relative paths are relative to the *default* agent's workspace.
_PATH_KEYS = ("system_file", "tools_file", "user_file", "banner_file")
_ACTIVE_TASK_STATES = ("queued", "running", "cancelling")



def _default_engine_home() -> Path:
    """Where the default agent's engine keeps its data (mirrors the engine)."""
    if os.environ.get("AGENT8088_HOME"):
        return Path(os.environ["AGENT8088_HOME"]).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "agent8088"
    return Path.home() / ".agent8088"


def _link_directory(source: Path, target: Path) -> None:
    """Make `target` show `source`'s contents without a copy.

    A directory junction on Windows (allowed without any privilege, unlike a
    symlink there), a symlink elsewhere. Sharing is wanted: when the user
    re-runs `/sandbox setup`, every agent sees the refreshed install at once.
    Python 3.8+ `shutil.rmtree` removes a junction without entering it, so
    deleting an agent leaves the shared install alone.
    """
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(source), str(target))
    else:
        target.symlink_to(source, target_is_directory=True)


class HubError(Exception):
    """A refusal with the HTTP status the phone should see."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------
# config.txt helpers (same key=value format the engine reads; lines we do not
# touch are kept exactly as they are)
# --------------------------------------------------------------------------

def read_config_text(path: Path) -> str:
    """Decode a config.txt the way the engine does (UTF-16 / UTF-8-BOM tolerant)."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def parse_config(text: str) -> dict:
    config: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        config[key.strip()] = value.strip()
    return config


def edit_config_text(text: str, updates: dict) -> str:
    """Set keys (str value) or remove them (None), preserving every other line."""
    for key, value in updates.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            raise ValueError(f"invalid config key {key!r}")
        if value is not None and ("\n" in str(value) or "\r" in str(value)):
            raise ValueError(f"invalid config value for {key!r}")
    newline = "\r\n" if "\r\n" in text else "\n"
    done: set[str] = set()
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
        if key is not None and key in updates:
            value = updates[key]
            if value is None or key in done:
                continue  # removed, or a duplicate of a line already rewritten
            out.append(f"{key}={value}")
            done.add(key)
        else:
            out.append(line)
    for key, value in updates.items():
        if value is not None and key not in done:
            out.append(f"{key}={value}")
    return newline.join(out) + (newline if out else "")


write_text_atomic = env.write_text_atomic  # kept under its old name for callers


def update_config(path: Path, updates: dict) -> None:
    path = Path(path)
    text = read_config_text(path) if path.exists() else ""
    new_text = edit_config_text(text, updates)
    if new_text != text or not path.exists():
        write_text_atomic(path, new_text)


_protect_private_file = env.protect_private_file


def copy_private_file(source: Path, target: Path) -> None:
    """Copy a key store so that the copy is never readable by other users, not
    even for a moment (created 0600 on POSIX; ACL tightened on Windows). The
    content is only moved between the two files - never logged or printed."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(target, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as out, open(source, "rb") as src:
            shutil.copyfileobj(src, out)
    except Exception:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    _protect_private_file(target)


def _same_path(a, b) -> bool:
    try:
        return (os.path.normcase(os.path.abspath(os.path.expanduser(str(a))))
                == os.path.normcase(os.path.abspath(os.path.expanduser(str(b)))))
    except (OSError, ValueError):
        return False


# Folder names Windows refuses or treats as devices.
_RESERVED_IDS = frozenset(["con", "prn", "aux", "nul"]
                          + [f"com{i}" for i in range(1, 10)] + [f"lpt{i}" for i in range(1, 10)])


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-")
    if slug in _RESERVED_IDS:
        slug = f"agent-{slug}"
    return slug


# --------------------------------------------------------------------------
# input validation
# --------------------------------------------------------------------------

def _clean_name(value) -> str:
    if not isinstance(value, str):
        raise HubError(400, "name must be text")
    name = value.strip()
    if not name:
        raise HubError(400, "name must not be empty")
    if len(name) > MAX_NAME:
        raise HubError(400, f"name is too long (max {MAX_NAME} characters)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise HubError(400, "name must be a single line of plain text")
    return name


def _clean_persona(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise HubError(400, "persona must be text")
    persona = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(persona) > MAX_PERSONA:
        raise HubError(400, f"persona is too long (max {MAX_PERSONA} characters)")
    if "\x00" in persona:
        raise HubError(400, "persona must be plain text")
    return persona


def _clean_provider(value) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not PROVIDER_RE.match(value.strip()):
        raise HubError(400, "provider must be a provider name such as 'ollama'")
    return value.strip()


def _clean_model(value) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise HubError(400, "model must be text")
    model = value.strip()
    if len(model) > MAX_MODEL or any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise HubError(400, "model must be a single line of plain text")
    return model


# --------------------------------------------------------------------------
# one agent
# --------------------------------------------------------------------------

class ManagedAgent:
    """A registry record plus the engine process that serves it."""

    def __init__(self, record: dict, server: AgentServer | None = None):
        self.record = record
        self.server = server
        self.lock = threading.RLock()   # serialises start / stop / reconfigure
        self.state = "stopped"          # running | starting | stopped | failed
        self.error = ""
        self.restarting = False         # the hub itself is restarting this engine
        # Durable tasks that already looked active when this engine process came
        # up: their worker died with an earlier process, so they are not "busy".
        self.stale_tasks: dict[str, object] = {}

    @property
    def id(self) -> str:
        return self.record["id"]

    @property
    def is_default(self) -> bool:
        return self.record["id"] == DEFAULT_ID


class Hub:
    def __init__(self, exe: str, default_server: AgentServer, home: Path | None = None):
        self.exe = exe
        # Absolute on purpose: each engine runs with its own working directory,
        # so a relative home would mean a different place to every one of them.
        self.home = Path(home if home else env.DESKTOP_HOME).expanduser().absolute()
        self.agents_dir = self.home / "agents"
        self.registry_path = self.home / "agents.json"
        self._reg_lock = threading.RLock()
        self._agents: dict[str, ManagedAgent] = {}
        self._closing = False
        self.security = None  # set by the bridge: its id and https addresses for /hub/info
        self._packaged_prompt: Path | None = None
        self._packaged_prompt_checked = False
        self._load(default_server)

    # ------------------------------------------------------------------ registry

    def _load(self, default_server: AgentServer) -> None:
        records: list[dict] = []
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8-sig"))
            if not (isinstance(data, dict) and isinstance(data.get("agents"), list)):
                raise ValueError("not an agent registry")
            records = [r for r in data["agents"] if isinstance(r, dict)]
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            env.log(f"hub: could not read {self.registry_path.name} ({e}); starting with the default agent only")
            self._keep_unreadable_registry()
        main_record = None
        for record in records:
            agent_id = record.get("id")
            if not isinstance(agent_id, str) or not ID_RE.match(agent_id):
                env.log(f"hub: skipping a registry entry with an invalid id: {agent_id!r}")
                continue
            if agent_id in self._agents or (agent_id == DEFAULT_ID and main_record):
                continue
            if not isinstance(record.get("name"), str) or not record["name"].strip():
                record["name"] = agent_id
            if not isinstance(record.get("persona"), str):
                record["persona"] = ""
            if not isinstance(record.get("created_at"), (int, float)):
                record["created_at"] = time.time()
            if agent_id == DEFAULT_ID:
                main_record = record
            else:
                self._agents[agent_id] = ManagedAgent(record)
        if main_record is None:
            main_record = {"id": DEFAULT_ID, "name": DEFAULT_NAME, "persona": "",
                           "created_at": time.time()}
        main = ManagedAgent(main_record, default_server)
        main.state = "running" if (default_server.alive or default_server.is_ready()) else "stopped"
        ordered = {DEFAULT_ID: main}
        ordered.update(self._agents)
        self._agents = ordered
        if main.state == "running":
            self._remember_stale_tasks(main)
        if (main_record.get("persona") or "").strip():
            # Keep the default agent's generated prompt in step with the engine's
            # base prompt (it may have changed with an engine update). The engine
            # that is already running picks it up at its next start.
            try:
                self._apply_prompt(main)
            except HubError as e:
                env.log(f"hub: the default agent's persona could not be refreshed: {e.message}")
        self._save()
        env.log(f"hub ready: {len(self._agents)} agent(s) "
                f"({', '.join(self._agents)})")

    def _keep_unreadable_registry(self) -> None:
        """Never overwrite a registry we could not parse: set it aside first."""
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            os.replace(self.registry_path,
                       self.registry_path.with_name(f"agents.unreadable-{stamp}.json"))
        except OSError:
            pass

    def _save(self) -> None:
        with self._reg_lock:
            payload = {"version": 1, "agents": [a.record for a in self._agents.values()]}
            write_text_atomic(self.registry_path, json.dumps(payload, indent=2) + "\n")

    def _get(self, agent_id: str | None) -> ManagedAgent:
        agent_id = agent_id or DEFAULT_ID
        agent = self._agents.get(agent_id) if isinstance(agent_id, str) else None
        if agent is None:
            raise HubError(404, f"unknown agent: {agent_id}")
        return agent

    # ------------------------------------------------------------------ paths

    def agent_dir(self, agent_id: str) -> Path:
        return self.agents_dir / agent_id

    def workspace_of(self, agent: ManagedAgent) -> Path:
        if agent.is_default:
            return Path(agent.server.workspace)
        return self.agent_dir(agent.id) / "workspace"

    def config_path_of(self, agent: ManagedAgent) -> Path:
        if not agent.is_default:
            return self.workspace_of(agent) / "config.txt"
        # The default engine finds its config the engine's own way:
        # AGENT8088_CONFIG, then config.txt in its folder, then the user's.
        if os.environ.get("AGENT8088_CONFIG"):
            return Path(os.environ["AGENT8088_CONFIG"]).expanduser()
        local = self.workspace_of(agent) / "config.txt"
        if local.is_file():
            return local
        for candidate in (Path.home() / ".agent8088" / "config.txt",
                          Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "agent8088" / "config.txt"):
            if candidate.is_file():
                return candidate
        return local

    def home_of(self, agent: ManagedAgent) -> Path | None:
        return None if agent.is_default else self.agent_dir(agent.id) / "home"

    def _inherit_sandbox_runtime(self, home: Path) -> None:
        """Give a fresh agent the sandbox setup the user already ran.

        The engine installs its sandbox (`/sandbox setup`) into its
        AGENT8088_HOME, and every agent has a home of its own - so without
        this, each new agent would refuse commands until the user ran the
        setup again in that agent's chat. On Windows that setup is two
        folders, not one: `runtime` (the sandbox runner) and `node` (the
        managed Node it runs on, provisioned because the machine's own Node
        was missing or too old); elsewhere only `runtime` exists. Each is
        shared into the agent's home by a link where the filesystem allows
        it, and copied where it does not. Checked on every engine start, one
        folder at a time, so an agent that got only `runtime` from an older
        hub picks up `node` on its next start. Best effort: an agent without
        them still runs, it just asks to be set up.
        """
        source_home = _default_engine_home()
        for name in ("runtime", "node"):
            source = source_home / name
            target = home / name
            if target.exists() or not source.is_dir():
                continue
            try:
                _link_directory(source, target)
                env.log(f"hub: sandbox {name} linked at {target}")
            except OSError:
                try:
                    shutil.copytree(source, target)
                    env.log(f"hub: sandbox {name} copied to {target}")
                except Exception as e:  # noqa: BLE001
                    env.log(f"hub: could not provide the sandbox {name} at {target}: {e}")
                    shutil.rmtree(target, ignore_errors=True)

    def system_path_of(self, agent: ManagedAgent) -> Path:
        return (self.agent_dir(agent.id) / "system.md").absolute()

    def _read_config(self, agent: ManagedAgent) -> dict:
        try:
            return parse_config(read_config_text(self.config_path_of(agent)))
        except (OSError, UnicodeDecodeError):
            return {}

    # ------------------------------------------------------------------ prompt

    def _packaged_system_md(self) -> Path | None:
        """The engine's own system.md, found without importing the engine."""
        if self._packaged_prompt_checked:
            return self._packaged_prompt
        found: Path | None = None
        try:
            spec = importlib.util.find_spec("agent8088")
            if spec and spec.origin:
                candidate = Path(spec.origin).parent / "system.md"
                if candidate.is_file():
                    found = candidate
        except Exception:  # noqa: BLE001
            found = None
        if found is None:
            # The engine may live in another environment: ask the Python that
            # sits next to its launcher.
            exe_dir = Path(self.exe).parent
            for name in ("python.exe", "python", "python3"):
                python = exe_dir / name
                if not python.exists():
                    continue
                try:
                    out = subprocess.run(
                        [str(python), "-c",
                         "import importlib.util as u;s=u.find_spec('agent8088');"
                         "print(s.origin if s and s.origin else '')"],
                        capture_output=True, text=True, timeout=30,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    origin = (out.stdout or "").strip().splitlines()[-1] if out.stdout.strip() else ""
                    candidate = Path(origin).parent / "system.md" if origin else None
                    if candidate and candidate.is_file():
                        found = candidate
                        break
                except Exception:  # noqa: BLE001
                    continue
        self._packaged_prompt = found
        self._packaged_prompt_checked = found is not None  # keep looking until found
        return found

    def _base_prompt_path(self) -> Path | None:
        """The prompt every persona is appended to: the default agent's own
        `system_file` if it sets one, else the engine's packaged system.md."""
        main = self._agents[DEFAULT_ID]
        custom = self._read_config(main).get("system_file", "")
        if custom and not _same_path(custom, self.system_path_of(main)):
            path = Path(custom).expanduser()
            if not path.is_absolute():
                path = self.workspace_of(main) / path
            return path
        original = main.record.get("base_system_file") or ""
        if original:
            return Path(original)
        return self._packaged_system_md()

    def _base_prompt_text(self) -> str:
        path = self._base_prompt_path()
        text = ""
        if path is not None:
            try:
                text = path.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeDecodeError):
                text = ""
        if not text:
            where = f" ({path})" if path else ""
            raise HubError(500, "a persona cannot be used: the engine's base prompt "
                                f"(system.md) was not found{where}")
        return text

    def _inherited_system_file(self) -> str | None:
        """A custom base prompt set by the default agent, as an absolute path."""
        main = self._agents[DEFAULT_ID]
        custom = self._read_config(main).get("system_file", "")
        if custom and not _same_path(custom, self.system_path_of(main)):
            path = Path(custom).expanduser()
            if not path.is_absolute():
                path = self.workspace_of(main) / path
            return str(path)
        return main.record.get("base_system_file") or None

    @staticmethod
    def _persona_block(persona: str) -> str:
        lines = []
        for line in persona.split("\n"):
            if line.strip() == _ENGINE_RUNTIME_HEADING:
                line = line.replace(_ENGINE_RUNTIME_HEADING, _ENGINE_RUNTIME_HEADING + " (persona note)")
            lines.append(line)
        return "\n".join(lines).strip()

    def _apply_prompt(self, agent: ManagedAgent) -> None:
        """Bring the agent's system file and its `system_file=` setting in line
        with its persona. Called before every start and after a persona change."""
        persona = (agent.record.get("persona") or "").strip()
        own = self.system_path_of(agent)
        config_path = self.config_path_of(agent)
        current = self._read_config(agent).get("system_file", "")
        if persona:
            base = self._base_prompt_text()
            if agent.is_default and current and not _same_path(current, own):
                # Remember the user's own base prompt so it can be put back.
                original = Path(current).expanduser()
                if not original.is_absolute():
                    original = self.workspace_of(agent) / original
                agent.record["base_system_file"] = str(original)
            write_text_atomic(own, base + PERSONA_HEADING + self._persona_block(persona) + "\n")
            if not _same_path(current, own) or not current:
                update_config(config_path, {"system_file": str(own)})
            return
        # No persona: drop our override, keep (or restore) a custom base prompt.
        if agent.is_default:
            if current and _same_path(current, own):
                original = agent.record.pop("base_system_file", None)
                update_config(config_path, {"system_file": original or None})
            else:
                agent.record.pop("base_system_file", None)
        elif current and _same_path(current, own):
            update_config(config_path, {"system_file": self._inherited_system_file()})

    # ------------------------------------------------------------------ state

    def _refresh_state(self, agent: ManagedAgent) -> str:
        if agent.state == "running":
            server = agent.server
            if server is None:
                agent.state = "stopped"
            elif server.proc is not None and server.proc.poll() is not None:
                agent.state = "failed"
                agent.error = (f"the engine stopped unexpectedly (exit code "
                               f"{server.proc.returncode}); it restarts on next use")
        return agent.state

    def _remember_stale_tasks(self, agent: ManagedAgent) -> None:
        agent.stale_tasks = {}
        tasks = agent.server.api("/api/tasks", timeout=5) if agent.server else None
        if isinstance(tasks, list):
            for task in tasks:
                if isinstance(task, dict) and self._task_looks_active(task):
                    agent.stale_tasks[str(task.get("id"))] = task.get("updated_at")

    @staticmethod
    def _task_looks_active(task: dict) -> bool:
        return bool(task.get("worker_active")) or task.get("state") in _ACTIVE_TASK_STATES

    def _busy(self, agent: ManagedAgent, status: dict | None = None) -> bool:
        """A chat turn is running, or a durable task is queued or running."""
        server = agent.server
        if server is None:
            return False
        if status is None:
            status = server.api("/api/status", timeout=2.5)
        if not isinstance(status, dict):
            return False
        if status.get("running_session"):
            return True
        tasks = server.api("/api/tasks", timeout=2.5)
        if isinstance(tasks, list):
            for task in tasks:
                if not isinstance(task, dict) or not self._task_looks_active(task):
                    continue
                task_id = str(task.get("id"))
                if task_id in agent.stale_tasks and agent.stale_tasks[task_id] == task.get("updated_at"):
                    continue  # left over from an engine process that is gone
                return True
        return False

    def summary(self, agent: ManagedAgent) -> dict:
        record = agent.record
        state = self._refresh_state(agent)
        provider = model = mode = ""
        busy = False
        live = None
        if state == "running" and agent.server is not None:
            live = agent.server.api("/api/status", timeout=2.5)
            if not isinstance(live, dict):
                live = None
                if not agent.server.alive and not agent.restarting:
                    # Nothing answers and no process of ours is behind it.
                    agent.state = state = "failed"
                    agent.error = "the engine is not answering; it restarts on next use"
        if live is not None:
            provider = str(live.get("provider") or "")
            model = str(live.get("model") or "")
            mode = str(live.get("permission_mode") or "")
            busy = self._busy(agent, live)
        else:
            config = self._read_config(agent)
            provider = config.get("default_provider", "")
            model = (config.get(f"provider.{provider}.model", "") if provider else "") \
                or config.get("model_name", "")
            mode = config.get("default_permission_mode", "") or "full-auto"
            if mode == "plan-only":
                mode = "readonly"  # what the engine does with a saved plan-only
        return {
            "id": record["id"],
            "name": record.get("name") or record["id"],
            "persona": record.get("persona") or "",
            "is_default": agent.is_default,
            "provider": provider,
            "model": model,
            "permission_mode": mode,
            "state": state,
            "busy": bool(busy),
            "error": agent.error if state == "failed" else "",
            "created_at": float(record.get("created_at") or 0.0),
        }

    def list_agents(self) -> list[dict]:
        with self._reg_lock:
            agents = list(self._agents.values())
        agents.sort(key=lambda a: (not a.is_default, float(a.record.get("created_at") or 0.0)))
        if len(agents) <= 1:
            return [self.summary(a) for a in agents]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(agents))) as pool:
            return list(pool.map(self.summary, agents))

    def info(self, bridge_port: int) -> dict:
        security = self.security
        if security is not None:
            bridge_id, addresses = security.bridge_id, security.addresses()
        else:
            bridge_id = str(env.load_state().get("bridge_id") or "")
            addresses = [f"https://{ip}:{bridge_port}" for ip in netinfo.usable_addresses()]
        return {
            "hub": 2,
            "version": __version__,
            "bridge_id": bridge_id,
            "name": socket.gethostname(),
            "platform": platform.system(),
            "addresses": addresses,
            "default_agent": DEFAULT_ID,
            "agents": self.list_agents(),
        }

    # ------------------------------------------------------------------ lifecycle

    def default_restarting(self) -> bool:
        """True while the hub itself restarts the default engine (so the app
        does not mistake that pause for the engine having died)."""
        return self._agents[DEFAULT_ID].restarting

    def _is_up(self, agent: ManagedAgent) -> bool:
        server = agent.server
        if agent.state != "running" or server is None:
            return False
        if server.proc is not None:
            return server.proc.poll() is None
        return agent.is_default  # an engine the app adopted rather than started

    def ensure_running(self, agent: ManagedAgent, wait: float = START_WAIT) -> bool:
        if self._is_up(agent):
            return True
        if self._closing:
            return False
        with agent.lock:
            if self._is_up(agent):
                return True
            if self._closing:
                return False
            return self._start_locked(agent, wait)

    def _start_locked(self, agent: ManagedAgent, wait: float) -> bool:
        agent.error = ""
        try:
            if agent.is_default:
                server = agent.server
                if server.alive or server.is_ready():
                    agent.state = "running"
                    return True
                agent.restarting = True
                agent.state = "starting"
                self._apply_prompt(agent)
            else:
                workspace = self.workspace_of(agent)
                if not (workspace / "config.txt").is_file():
                    raise HubError(500, f"the agent's folder is missing ({workspace})")
                home = self.home_of(agent)
                home.mkdir(parents=True, exist_ok=True)
                self._inherit_sandbox_runtime(home)
                agent.state = "starting"
                self._apply_prompt(agent)
                if agent.server is not None and agent.server.alive:
                    agent.server.stop()  # a leftover from a failed start
                server = AgentServer(
                    self.exe, workspace, port=ephemeral_port(),
                    # Its own home, but schedules it adds are real ones that run
                    # as this agent (a scratch home would only record them).
                    extra_env={"AGENT8088_HOME": str(home), "AGENT8088_SYSTEM_SCHEDULES": "1"},
                    # One shared config/permission override would defeat per-agent settings.
                    drop_env=("AGENT8088_CONFIG", "AGENT8088_PERMISSION"),
                    log_path=self.agent_dir(agent.id) / "engine.log",
                    label=f"agent '{agent.id}' engine")
                agent.server = server
            if self._closing:
                agent.state, agent.restarting = "stopped", False
                return False
            ok = server.start(wait=wait)
        except HubError as e:
            agent.state, agent.error, agent.restarting = "failed", e.message, False
            env.log(f"hub: agent '{agent.id}' could not start: {e.message}")
            return False
        except Exception as e:  # noqa: BLE001
            agent.state, agent.error, agent.restarting = "failed", f"could not start the engine: {e}", False
            env.log(f"hub: agent '{agent.id}' could not start: {e}")
            return False
        agent.restarting = False
        if self._closing and not agent.is_default:
            server.stop()  # the app began to quit while this engine was coming up
            agent.state = "stopped"
            return False
        if ok:
            agent.state = "running"
            self._remember_stale_tasks(agent)
            self._save()  # _apply_prompt may have touched the record
            return True
        code = server.proc.returncode if server.proc is not None else None
        log_name = "agent-web.log" if agent.is_default else f"agents/{agent.id}/engine.log"
        if code is not None:
            agent.error = f"the engine exited while starting (exit code {code}); see {log_name}"
        else:
            agent.error = f"the engine did not become ready within {int(wait)} s; see {log_name}"
        if not agent.is_default:
            server.stop()  # no half-started engine, and no open log handle, left behind
        agent.state = "failed"
        return False

    @staticmethod
    def _abort_start(agent: ManagedAgent) -> None:
        """If the engine is still coming up, end it now. Its starter holds the
        agent's lock while it waits; this is what lets that wait finish."""
        if agent.state == "starting" and agent.server is not None and not agent.is_default:
            agent.server.stop()

    def _stop_locked(self, agent: ManagedAgent) -> None:
        if agent.server is not None:
            agent.server.stop()
        agent.state = "stopped"
        agent.error = ""
        agent.stale_tasks = {}

    def upstream_port(self, agent_id: str | None, wait: float = START_WAIT) -> int:
        """Loopback port of the agent's engine, starting it first if needed."""
        agent = self._get(agent_id)
        if not self.ensure_running(agent, wait):
            if self._closing:
                raise HubError(503, "the mobile bridge is shutting down")
            if agent.state == "starting":
                raise HubError(504, "the agent's engine is still starting; try again shortly")
            raise HubError(502, agent.error or "the agent's engine did not start")
        return agent.server.port

    def shutdown(self) -> None:
        """Stop every engine the hub started (the default engine stays with the app)."""
        if self._closing:
            return
        self._closing = True
        workers = []
        for agent in list(self._agents.values()):
            if agent.is_default or agent.server is None:
                continue

            def _stop(a=agent):
                self._abort_start(a)
                with a.lock:
                    self._stop_locked(a)

            thread = threading.Thread(target=_stop, daemon=True)
            thread.start()
            workers.append(thread)
        for thread in workers:
            thread.join(timeout=30)
        env.log("hub: all extra agents stopped")

    # ------------------------------------------------------------------ operations

    def _known_providers(self) -> set[str] | None:
        """Provider names the default engine knows, or None when it cannot say."""
        main = self._agents[DEFAULT_ID]
        if main.server is None or main.state != "running":
            return None
        data = main.server.api("/api/providers", timeout=5)
        if not isinstance(data, dict):
            return None
        names = set(data.get("configured") or []) | set(data.get("builtins") or [])
        return {str(n) for n in names} or None

    def create_agent(self, body) -> dict:
        if not isinstance(body, dict):
            raise HubError(400, "expected a JSON object")
        name = _clean_name(body.get("name"))
        persona = _clean_persona(body.get("persona"))
        provider = _clean_provider(body.get("provider"))
        model = _clean_model(body.get("model"))
        mode = body.get("permission_mode")
        if mode in (None, ""):
            mode = "full-auto"
        if mode not in STORED_MODES:
            raise HubError(400, f"permission_mode must be one of: {', '.join(STORED_MODES)}")
        copy_keys = body.get("copy_keys", True)
        if not isinstance(copy_keys, bool):
            raise HubError(400, "copy_keys must be true or false")
        agent_id = slugify(name)
        if not agent_id:  # a name with no Latin letters or digits
            agent_id = f"agent-{int(time.time() * 1000) % 0xFFFFFFF:07x}"
        if not ID_RE.match(agent_id):
            raise HubError(400, "name cannot be turned into an agent id")
        if agent_id in self._agents:
            raise HubError(409, f"an agent with the id '{agent_id}' already exists")
        if provider:
            known = self._known_providers()
            if known is not None and provider not in known:
                raise HubError(400, f"unknown provider: {provider}")

        with self._reg_lock:
            if agent_id in self._agents:
                raise HubError(409, f"an agent with the id '{agent_id}' already exists")
            folder = self.agent_dir(agent_id)
            if folder.exists():
                raise HubError(409, f"a folder for the id '{agent_id}' already exists")
            main = self._agents[DEFAULT_ID]
            main_config_path = self.config_path_of(main)
            try:
                main_text = read_config_text(main_config_path)
            except (OSError, UnicodeDecodeError) as e:
                raise HubError(500, f"the default agent's config.txt could not be read: {e}")
            main_config = parse_config(main_text)
            if persona:
                self._base_prompt_text()  # refuse now rather than at first start

            updates: dict[str, str | None] = {"default_permission_mode": mode}
            for key in _NEVER_INHERIT:
                if key in main_config:
                    updates[key] = None
            main_workspace = self.workspace_of(main)
            for key in _PATH_KEYS:
                value = main_config.get(key, "")
                if value and not Path(value).expanduser().is_absolute():
                    updates[key] = str(main_workspace / Path(value).expanduser())
            # Never inherit the default agent's persona file.
            updates["system_file"] = self._inherited_system_file()
            effective_provider = provider or main_config.get("default_provider", "")
            if provider:
                updates["default_provider"] = provider
            if model:
                if effective_provider:
                    updates[f"provider.{effective_provider}.model"] = model
                else:
                    updates["model_name"] = model

            record = {"id": agent_id, "name": name, "persona": persona,
                      "created_at": time.time()}
            agent = ManagedAgent(record)
            try:
                workspace = folder / "workspace"
                workspace.mkdir(parents=True)
                (folder / "home").mkdir()
                write_text_atomic(workspace / "config.txt", edit_config_text(main_text, updates))
                if copy_keys:
                    source = main_config_path.parent / ".env"
                    if source.is_file():
                        copy_private_file(source, workspace / ".env")
                self._agents[agent_id] = agent
                if persona:
                    self._apply_prompt(agent)
            except HubError:
                self._agents.pop(agent_id, None)
                self._discard_half_made(folder)
                raise
            except Exception as e:  # noqa: BLE001
                self._agents.pop(agent_id, None)
                self._discard_half_made(folder)
                raise HubError(500, f"could not create the agent: {e}")
            self._save()
        env.log(f"hub: created agent '{agent_id}'")
        return self.summary(agent)

    def _discard_half_made(self, folder: Path) -> None:
        """A folder left by a failed create goes to the trash too (nothing is erased)."""
        try:
            if folder.exists():
                self._move_to_trash(folder, folder.name)
        except Exception:  # noqa: BLE001
            pass

    def update_agent(self, agent_id: str, body) -> dict:
        agent = self._get(agent_id)
        if not isinstance(body, dict):
            raise HubError(400, "expected a JSON object")
        known = ("name", "persona", "provider", "model", "permission_mode")
        if not any(key in body for key in known):
            raise HubError(400, f"nothing to change; send any of: {', '.join(known)}")
        name = _clean_name(body["name"]) if "name" in body else None
        persona = _clean_persona(body["persona"]) if "persona" in body else None
        provider = _clean_provider(body.get("provider"))
        model = _clean_model(body.get("model"))
        mode = body.get("permission_mode")
        if mode is not None and mode not in LIVE_MODES:
            raise HubError(400, f"permission_mode must be one of: {', '.join(LIVE_MODES)}")

        with agent.lock:
            record = agent.record
            running = self._refresh_state(agent) == "running" and self._is_up(agent)
            persona_changes = persona is not None and persona != (record.get("persona") or "")
            if persona_changes:
                if running and self._busy(agent):
                    raise HubError(409, "agent is busy")
                if persona:
                    self._base_prompt_text()
            if mode == "plan-only" and not running:
                raise HubError(409, "plan-only can only be switched on while the agent is running")

            if provider or model:
                self._set_model(agent, provider, model, running)
            if mode is not None:
                self._set_mode(agent, mode, running)
            if name is not None:
                record["name"] = name
            if persona_changes:
                record["persona"] = persona
                self._apply_prompt(agent)
                if running:
                    self._restart_for_prompt(agent)
            self._save()
        return self.summary(agent)

    def _set_model(self, agent: ManagedAgent, provider: str, model: str, running: bool) -> None:
        if running:
            target = provider
            if not target:
                status = agent.server.api("/api/status", timeout=5) or {}
                target = str(status.get("provider") or "")
            code, payload = agent.server.call("POST", "/api/model/switch",
                                              {"provider": target, "model": model})
            if code != 200:
                detail = payload.get("error") if isinstance(payload, dict) else str(payload)
                raise HubError(502 if code in (0, 500) else 400,
                               f"the engine refused the model change: {detail}")
            return  # the engine has written it to config.txt itself
        config = self._read_config(agent)
        target = provider or config.get("default_provider", "")
        updates: dict[str, str | None] = {}
        if provider:
            known = self._known_providers()
            if known is not None and provider not in known:
                raise HubError(400, f"unknown provider: {provider}")
            updates["default_provider"] = provider
        if model:
            if target:
                updates[f"provider.{target}.model"] = model
            else:
                updates["model_name"] = model
        if updates:
            update_config(self.config_path_of(agent), updates)

    def _set_mode(self, agent: ManagedAgent, mode: str, running: bool) -> None:
        if running:
            code, payload = agent.server.call("POST", "/api/mode", {"mode": mode})
            if code != 200:
                detail = payload.get("error") if isinstance(payload, dict) else str(payload)
                raise HubError(502 if code in (0, 500) else 400,
                               f"the engine refused the mode change: {detail}")
        if mode in STORED_MODES:
            # The engine keeps the mode in memory only; save it for the next start.
            update_config(self.config_path_of(agent), {"default_permission_mode": mode})

    def _restart_for_prompt(self, agent: ManagedAgent) -> None:
        """A changed persona only takes effect in a fresh engine process."""
        if agent.is_default:
            # The app treats a dead default engine as "quit", so bring it
            # straight back instead of leaving it down until the next request.
            agent.restarting = True
            try:
                gateway = agent.server.gateway_running()  # stop() ends it too
                agent.server.stop()
                agent.state = "stopped"
                if self._start_locked(agent, START_WAIT) and gateway:
                    agent.server.start_gateway()
            finally:
                agent.restarting = False
        else:
            self._stop_locked(agent)  # comes back on next use

    def start_agent(self, agent_id: str, wait: float | None) -> dict:
        agent = self._get(agent_id)
        if wait and wait > 0:
            self.ensure_running(agent, min(float(wait), MAX_START_WAIT))
        elif not self._is_up(agent):
            threading.Thread(target=self.ensure_running, args=(agent, BACKGROUND_START_WAIT),
                             daemon=True).start()
            deadline = time.time() + 1.0
            while time.time() < deadline and agent.state in ("stopped", "failed"):
                time.sleep(0.05)
        return self.summary(agent)

    def stop_agent(self, agent_id: str, force: bool = False) -> dict:
        agent = self._get(agent_id)
        if agent.is_default:
            raise HubError(409, "the default agent cannot be stopped from the phone")
        if force:
            self._abort_start(agent)
        with agent.lock:
            if not force and self._is_up(agent) and self._busy(agent):
                raise HubError(409, "agent is busy")
            self._stop_locked(agent)
        return self.summary(agent)

    def _move_to_trash(self, folder: Path, label: str) -> Path:
        trash = self.agents_dir / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = trash / f"{label}-{stamp}"
        counter = 1
        while target.exists():
            counter += 1
            target = trash / f"{label}-{stamp}-{counter}"
        last_error: Exception | None = None
        for _ in range(12):  # Windows releases a stopped engine's files a moment late
            try:
                os.rename(folder, target)
                return target
            except OSError as e:
                last_error = e
                time.sleep(0.5)
        raise HubError(500, f"could not move the agent's folder to the trash: {last_error}")

    def delete_agent(self, agent_id: str) -> None:
        agent = self._get(agent_id)
        if agent.is_default:
            raise HubError(409, "the default agent cannot be deleted")
        self._abort_start(agent)
        with agent.lock:
            self._stop_locked(agent)
            folder = self.agent_dir(agent.id)
            moved = None
            if folder.exists():
                moved = self._move_to_trash(folder, agent.id)
            with self._reg_lock:
                self._agents.pop(agent.id, None)
                self._save()
        env.log(f"hub: deleted agent '{agent_id}'" + (f" (kept in {moved})" if moved else ""))

    # ------------------------------------------------------------------ HTTP

    def handle(self, method: str, path: str, query: str, body: bytes,
               bridge_port: int) -> tuple[int, object]:
        """Answer one /hub/... request: (HTTP status, JSON-serialisable payload)."""
        try:
            return self._route(method.upper(), path, query, body, bridge_port)
        except HubError as e:
            return e.status, {"error": e.message}
        except Exception as e:  # noqa: BLE001
            env.log(f"hub: {method} {path} failed: {type(e).__name__}: {e}")
            return 500, {"error": f"the hub hit an unexpected problem: {e}"}

    @staticmethod
    def _json_body(body: bytes) -> dict:
        if not body or not body.strip():
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HubError(400, "the request body is not valid JSON")
        if not isinstance(data, dict):
            raise HubError(400, "expected a JSON object")
        return data

    def _route(self, method: str, path: str, query: str, body: bytes,
               bridge_port: int) -> tuple[int, object]:
        parts = [p for p in path.split("/") if p]  # ["hub", ...]
        params = parse_qs(query or "", keep_blank_values=True)
        if parts == ["hub", "info"]:
            self._only(method, "GET")
            return 200, self.info(bridge_port)
        if parts == ["hub", "agents"]:
            if method == "GET":
                return 200, self.list_agents()
            self._only(method, "POST", "GET")
            return 201, {"agent": self.create_agent(self._json_body(body))}
        if len(parts) == 3 and parts[:2] == ["hub", "agents"]:
            agent_id = parts[2]
            if method == "GET":
                return 200, {"agent": self.summary(self._get(agent_id))}
            if method == "PATCH":
                return 200, {"agent": self.update_agent(agent_id, self._json_body(body))}
            if method == "DELETE":
                self.delete_agent(agent_id)
                return 200, {"ok": True}
            self._only(method, "GET", "PATCH", "DELETE")
        if len(parts) == 4 and parts[:2] == ["hub", "agents"] and parts[3] in ("start", "stop"):
            self._only(method, "POST")
            agent_id = parts[2]
            if parts[3] == "start":
                wait = None
                if "wait" in params:
                    try:
                        wait = float(params["wait"][-1] or 0)
                    except ValueError:
                        raise HubError(400, "wait must be a number of seconds")
                    if wait < 0:
                        raise HubError(400, "wait must be a number of seconds")
                return 200, {"agent": self.start_agent(agent_id, wait)}
            force = (params.get("force", ["0"])[-1] or "").lower() in ("1", "true", "yes")
            return 200, {"agent": self.stop_agent(agent_id, force)}
        raise HubError(404, f"no such hub endpoint: {path}")

    @staticmethod
    def _only(method: str, *allowed: str) -> None:
        if method not in allowed:
            raise HubError(405, f"use {' or '.join(allowed)} here")
