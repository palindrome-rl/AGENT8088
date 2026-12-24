"""`agent8088 --mobile`: start the engine, the agent hub and the bridge, and
keep them running until Ctrl+C (or `agent8088 --mobile-stop`).

The default agent is an ordinary `agent8088 --web` process started in the
current folder with the user's normal config and data folder. Further agents
made from the phone run as their own engine processes (hub.py). The phone
connects to the bridge only; every engine listens on loopback.
"""
from __future__ import annotations

import signal
import threading
import webbrowser

from . import APP_NAME, __version__, env

MISSING = ("Mobile access needs packages this install is missing. Run `agent8088 --update`,\n"
           "or install them into Agent8088's environment: pip install cryptography qrcode")


def missing_packages() -> list[str]:
    missing = []
    for module, package in (("cryptography", "cryptography"), ("qrcode", "qrcode")):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    return missing


def run(port: int = 8188, web_port: int | None = None, home: str | None = None,
        interface: str | None = None, open_page: bool = True) -> int:
    if home:
        env.set_home(home)
    missing = missing_packages()
    if missing:
        print(f"{APP_NAME}: missing {', '.join(missing)}.\n{MISSING}")
        return 1

    from .admin import EngineState
    from .bridge import Bridge
    from .hub import Hub
    from .server import AgentServer

    location = env.find_engine()
    if location.exe is None:
        print(f"{APP_NAME}: {location.error}")
        return 1
    if interface:
        env.save_state({"preferred_interface": interface})
    env.log(f"{APP_NAME} {__version__} starting; state in {env.DESKTOP_HOME}")

    stop = threading.Event()
    server = AgentServer(location.exe, env.workspace_dir(), port=web_port, label="engine (main)")
    hub = bridge = None

    def _terminate(*_a):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGBREAK"):
        try:
            signal.signal(getattr(signal, name), _terminate)
        except (ValueError, OSError, AttributeError):
            pass
    try:
        if not server.start():
            print(f"{APP_NAME}: the engine did not start; see {env.DESKTOP_HOME / 'agent-web.log'}")
            return 1
        hub = Hub(location.exe, server)
        engine = EngineState(location)
        bridge = Bridge(hub, server.port, port, engine, on_shutdown=stop.set)
        bridge.start()
        page = bridge.admin.pair_url
        print()
        print(f"{APP_NAME} is running.")
        print(f"  Phones connect on port {port} (TLS, certificate {bridge.security.fingerprint[:16]}...).")
        print(f"  Pair a phone: open {page}")
        print("  and scan the code with the Agent8088 app.")
        print(f"  Web UI on this computer: {server.url}")
        print("  Ctrl+C stops it.")
        print()
        if open_page:
            try:
                webbrowser.open(page)
            except Exception:  # noqa: BLE001 - no browser: the link is printed
                pass
        while not stop.is_set():
            if server.proc is not None and server.proc.poll() is not None and not hub.default_restarting():
                env.log("the main engine stopped; shutting down")
                break
            stop.wait(2)
        return 0
    except KeyboardInterrupt:
        return 130
    except OSError as e:  # the port is taken, most often
        print(f"{APP_NAME}: could not start: {e}")
        return 1
    finally:
        if bridge is not None:
            bridge.stop()
        if hub is not None:
            hub.shutdown()
        server.stop()
        env.log("mobile access stopped")


def stop_running(timeout: float = 60.0) -> int:
    """Ask a running `agent8088 --mobile` to shut down, through its loopback
    admin listener and the key in its user-only runtime file."""
    import json
    import time
    import urllib.request

    from . import admin

    runtime = admin.read_runtime()
    if not runtime:
        print(f"{APP_NAME} is not running.")
        return 0
    port, key = int(runtime.get("admin_port") or 0), str(runtime.get("admin_key") or "")
    if not (port and key):
        print(f"{APP_NAME}: its runtime file is incomplete; stop it with Ctrl+C.")
        return 1
    request = urllib.request.Request(f"http://127.0.0.1:{port}/admin/shutdown", data=b"{}", method="POST",
                                     headers={"X-Admin-Key": key, "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as reply:
            ok = reply.status == 200 and bool(json.loads(reply.read()).get("ok"))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        print(f"{APP_NAME} did not answer; it may already have stopped.")
        return 1
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and admin.read_runtime():
        time.sleep(0.5)
    print(f"{APP_NAME} stopped.")
    return 0
