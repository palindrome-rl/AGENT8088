"""Manage the Agent8088 web-server and gateway processes."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import env


# Engines listen on loopback. A system-wide HTTP proxy (environment variables,
# or Internet Options on Windows) must never be asked to reach them.
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def free_port(preferred: int = 8180) -> int:
    for port in [preferred, 0]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
        except OSError:
            continue
    raise RuntimeError("no free loopback port")


def ephemeral_port() -> int:
    """A loopback port picked by the OS (used for the extra agents' engines)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def stop_process_tree(proc: subprocess.Popen | None, timeout: float = 10.0) -> None:
    """Stop a child process and whatever it started.

    On Windows the `agent8088.exe` console-script launcher (and a venv's
    `python.exe` redirector) run the real interpreter as a *child*; killing
    only the launcher can leave the engine alive. `taskkill /T` takes the whole
    tree. Everywhere else terminate-then-kill is enough.
    """
    if proc is None or proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            system_root = os.environ.get("SystemRoot") or r"C:\Windows"
            taskkill = Path(system_root) / "System32" / "taskkill.exe"
            subprocess.run(
                [str(taskkill) if taskkill.exists() else "taskkill",
                 "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:  # noqa: BLE001 - fall through to terminate()
            env.log(f"taskkill failed for pid {proc.pid}: {e}")
    try:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
    except OSError:
        pass


class AgentServer:
    """Runs `agent8088 --web` as a child process and watches its health.

    `extra_env` / `drop_env` adjust the child's environment (the hub uses them
    to give every extra agent its own AGENT8088_HOME), `log_path` moves the
    engine log, `label` names the engine in desktop.log.
    """

    def __init__(self, exe: str, workspace: Path, port: int | None = None, *,
                 extra_env: dict | None = None, drop_env: tuple = (),
                 log_path: Path | None = None, label: str = "agent web server"):
        self.exe = exe
        self.workspace = Path(workspace)
        self.port = port or free_port()
        self.proc: subprocess.Popen | None = None
        self.gateway_proc: subprocess.Popen | None = None
        self.extra_env = dict(extra_env or {})
        self.drop_env = tuple(drop_env)
        self.log_path = Path(log_path) if log_path else None
        self.label = label
        self._log_fh = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def alive(self) -> bool:
        """The child process we started is still running."""
        return self.proc is not None and self.proc.poll() is None

    def api(self, path: str, timeout: float = 5.0) -> dict | None:
        try:
            with _LOCAL.open(f"{self.url}{path}", timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception:
            return None

    def call(self, method: str, path: str, payload: dict | None = None,
             timeout: float = 30.0) -> tuple[int, object]:
        """One JSON request to the engine: (status, parsed body). Status 0 means
        the engine could not be reached at all."""
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(f"{self.url}{path}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _LOCAL.open(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
        except Exception as e:  # noqa: BLE001 - refused, reset, timeout
            return 0, {"error": f"engine not reachable: {e}"}
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, raw

    def is_ready(self) -> bool:
        return self.api("/api/status", timeout=3) is not None

    def _child_env(self) -> dict | None:
        if not self.extra_env and not self.drop_env:
            return None  # inherit, exactly as before
        child = dict(os.environ)
        for key in self.drop_env:
            child.pop(key, None)
        child.update({k: str(v) for k, v in self.extra_env.items()})
        return child

    def start(self, wait: float = 180.0) -> bool:
        """Start the web server; the first run may build the frontend, so be patient."""
        if self.is_ready():
            return True
        self.workspace.mkdir(parents=True, exist_ok=True)
        env.DESKTOP_HOME.mkdir(parents=True, exist_ok=True)
        log_path = self.log_path or (env.DESKTOP_HOME / "agent-web.log")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if self._log_fh:
            try:
                self._log_fh.close()
            except OSError:
                pass
        self._log_fh = log_path.open("ab")
        self.proc = subprocess.Popen(
            [self.exe, "--web", "--web-port", str(self.port)],
            cwd=str(self.workspace),
            env=self._child_env(),
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        env.log(f"{self.label} starting (pid {self.proc.pid}, port {self.port})")
        deadline = time.time() + wait
        while time.time() < deadline:
            if self.proc.poll() is not None:
                env.log(f"{self.label} exited early rc={self.proc.returncode}; see {log_path.name}")
                return False
            if self.is_ready():
                env.log(f"{self.label} ready at {self.url}")
                return True
            time.sleep(0.8)
        env.log(f"{self.label} did not become ready in time")
        return False

    def stop(self) -> None:
        self.stop_gateway()
        stop_process_tree(self.proc)
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None
        env.log(f"{self.label} stopped")

    # --- messaging gateway (Slack / Discord / WhatsApp / Telegram / email) ---

    def gateway_running(self) -> bool:
        return self.gateway_proc is not None and self.gateway_proc.poll() is None

    def start_gateway(self) -> bool:
        if self.gateway_running():
            return True
        fh = (env.DESKTOP_HOME / "agent-gateway.log").open("ab")
        self.gateway_proc = subprocess.Popen(
            [self.exe, "--gateway"],
            cwd=str(self.workspace),
            stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        env.log(f"gateway started (pid {self.gateway_proc.pid})")
        return True

    def stop_gateway(self) -> None:
        if self.gateway_running():
            stop_process_tree(self.gateway_proc)
            env.log("gateway stopped")
        self.gateway_proc = None

    def run_doctor(self) -> str:
        try:
            out = subprocess.run([self.exe, "--doctor"], cwd=str(self.workspace),
                                 capture_output=True, text=True, timeout=180)
            return (out.stdout or "") + (out.stderr or "")
        except Exception as e:  # noqa: BLE001
            return f"doctor failed to run: {e}"


class StatusWatcher(threading.Thread):
    """Polls /api/status and fires callbacks on approval-pending / task-finished."""

    def __init__(self, server: AgentServer, on_event, interval: float = 5.0):
        super().__init__(daemon=True)
        self.server = server
        self.on_event = on_event
        self.interval = interval
        self._last: dict = {}
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            status = self.server.api("/api/status") or {}
            try:
                self._diff(status)
            except Exception:  # noqa: BLE001
                pass
            self._last = status
            self._stop.wait(self.interval)

    def _diff(self, status: dict):
        def flag(d, *keys):
            for k in keys:
                v = d.get(k)
                if v:
                    return v
            return None

        pending_now = flag(status, "pending_approval", "approval_pending", "pending_approvals")
        pending_before = flag(self._last, "pending_approval", "approval_pending", "pending_approvals")
        if pending_now and not pending_before:
            self.on_event("approval", "Agent8088 is waiting for your approval.")

        busy_before = flag(self._last, "busy", "running", "task_running")
        busy_now = flag(status, "busy", "running", "task_running")
        if busy_before and not busy_now:
            self.on_event("done", "Agent8088 finished its task.")
