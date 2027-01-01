"""In a disposable container, stopping a command leaves the servers it started in the background running.

A command that started a server with `&` and then ran past its time limit took the server down with it, a server that
logged to the command's output got a broken pipe once the run ended, and service_start refused to work without a
sandbox. Outside a disposable container nothing changes: a stopped command goes as a whole.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc, POSIX signals")

SRC = str(Path(__file__).resolve().parent.parent / "src")
SERVER = f"{sys.executable} -u -m http.server"


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _up(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def _wait(condition, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def _kill_port(port):
    import psutil
    for proc in psutil.process_iter():
        try:
            listing = proc.net_connections if hasattr(proc, "net_connections") else proc.connections
            if any(c.laddr and c.laddr.port == port for c in listing(kind="inet")):
                proc.kill()
        except (psutil.Error, OSError):
            pass


@pytest.fixture
def port():
    number = _free_port()
    yield number
    _kill_port(number)


@pytest.fixture
def container(engine, monkeypatch):
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", True)
    return engine


def test_timeout_keeps_a_background_server_and_names_it(container, port):
    out = container._exec_process(f"{SERVER} {port} >/dev/null 2>&1 & sleep 60", timeout=3, shell=True)
    assert "timed out after 3s" in out
    assert "Still running in the background" in out and f"port {port}" in out
    assert _up(port)


def test_timeout_keeps_a_server_that_logs_to_the_command(container, port):
    started = time.monotonic()
    out = container._exec_process(f"{SERVER} {port} & sleep 60", timeout=3, shell=True)
    assert time.monotonic() - started < 15
    assert f"port {port}" in out
    for _ in range(3):
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).status == 200


def test_timeout_still_stops_the_command_itself(container, port, tmp_path):
    marker = tmp_path / "pid"
    container._exec_process(f"{SERVER} {port} >/dev/null 2>&1 & sh -c 'echo $$ > {marker}; exec sleep 60'; echo done",
                            timeout=3, shell=True)
    pid = int(marker.read_text())
    assert _wait(lambda: not Path(f"/proc/{pid}").exists()
                 or "State:\tZ" in Path(f"/proc/{pid}/status").read_text())
    assert _up(port)


@pytest.mark.parametrize("command", [
    "{server} {port}",                       # the shell becomes the server
    "{server} {port}; echo done",            # the server is what the shell waits for
    "{server} {port} 2>&1 | cat; echo done", # a pipeline is one program
])
def test_a_server_in_the_foreground_is_stopped(container, port, command):
    out = container._exec_process(command.format(server=SERVER, port=port), timeout=3, shell=True)
    assert "timed out" in out and "Still running" not in out
    assert _wait(lambda: not _up(port))


def test_a_server_started_by_the_foreground_program_is_stopped_with_it(container, port, tmp_path):
    script = tmp_path / "suite.py"
    script.write_text(f"import subprocess, sys, time\n"
                      f"subprocess.Popen([sys.executable, '-m', 'http.server', '{port}'])\ntime.sleep(60)\n")
    out = container._exec_process(f"{sys.executable} {script}; echo done", timeout=4, shell=True)
    assert "Still running" not in out
    assert _wait(lambda: not _up(port))


def test_a_background_job_that_serves_nothing_is_stopped(container, tmp_path):
    marker = tmp_path / "pid"
    out = container._exec_process(f"sleep 61 & echo $! > {marker}; sleep 60; echo done", timeout=2, shell=True)
    assert "Still running" not in out
    pid = int(marker.read_text())
    assert _wait(lambda: not Path(f"/proc/{pid}").exists()
                 or "State:\tZ" in Path(f"/proc/{pid}/status").read_text())


def test_wait_for_background_jobs_keeps_the_server(container, port):
    out = container._exec_process(f"{SERVER} {port} >/dev/null 2>&1 & wait", timeout=3, shell=True)
    assert f"port {port}" in out
    assert _up(port)


def test_stopping_the_run_keeps_the_server(container, port):
    import threading
    runner = threading.Thread(target=container._exec_process, daemon=True,
                              args=(f"{SERVER} {port} >/dev/null 2>&1 & sleep 60; echo done",),
                              kwargs={"timeout": 50, "shell": True})
    runner.start()
    assert _wait(lambda: _up(port))
    assert container.kill_running_commands() == 1
    runner.join(timeout=10)
    assert not runner.is_alive()
    assert _up(port)


def test_outside_a_container_the_whole_command_still_goes(engine, monkeypatch, port):
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    out = engine._exec_process(f"{SERVER} {port} >/dev/null 2>&1 & sleep 60", timeout=3, shell=True)
    assert out.strip() == "Command timed out after 3s."
    assert _wait(lambda: not _up(port))


def _run_session(tmp_path, code, **config):
    """A whole Agent8088 process that runs `code` and exits."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (tmp_path / "config.txt").write_text("".join(f"{k}={v}\n" for k, v in {
        "project_root": tmp_path, "allowed_paths": "/", **config}.items()))
    env = {**os.environ, "AGENT8088_HOME": str(home), "AGENT8088_CONFIG": str(tmp_path / "config.txt"),
           "AGENT8088_DISPOSABLE_CONTAINER": "1", "AGENT8088_SANDBOX": "local", "PYTHONPATH": SRC}
    done = subprocess.run([sys.executable, "-c", "from agent8088 import engine as e\ne.PERMISSION_MODE = 'full-auto'\n"
                           + textwrap.dedent(code)], env=env, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def test_a_server_logging_to_the_command_survives_the_end_of_the_run(tmp_path, port):
    _run_session(tmp_path, f"print(e._exec_process('{SERVER} {port} & sleep 1', timeout=20, shell=True))")
    for _ in range(3):      # each request makes the server write a log line
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).status == 200


START = ("print(e.run_tool('service_start', {{'name': 'web', 'command': "
         "'{python} -m http.server {{port}} --bind 127.0.0.1', 'port': '{port}'}}))")


def test_service_runs_directly_and_outlives_the_run(tmp_path, port):
    out = _run_session(tmp_path, START.format(python=sys.executable, port=port))
    assert f"running and answering at http://127.0.0.1:{port}/" in out
    assert "left running after you finish" in out and "inside the sandbox" not in out
    assert _up(port)
    # It is no leftover of a crashed session: the next one leaves it alone.
    assert json.loads((tmp_path / "home" / "services.json").read_text()) == []
    _run_session(tmp_path, "print(e.run_tool('service_status', {}))")
    assert _up(port)


def test_service_can_be_stopped_by_the_run(tmp_path, port):
    out = _run_session(tmp_path, START.format(python=sys.executable, port=port)
                       + "\nprint(e.run_tool('service_stop', {'name': 'web'}))")
    assert "Stopped web." in out
    assert _wait(lambda: not _up(port))


def test_services_keep_after_exit_0_stops_them_with_the_run(tmp_path, port):
    out = _run_session(tmp_path, START.format(python=sys.executable, port=port), services_keep_after_exit=0)
    assert "running and answering" in out and "left running" not in out
    assert _wait(lambda: not _up(port))


def test_sigterm_during_a_command_leaves_its_server(tmp_path, port):
    """A harness that stops the run with SIGTERM: the handler ends with os._exit, so nothing else cleans up."""
    code = textwrap.dedent(f"""
        import os, signal
        from agent8088 import engine as e
        signal.signal(signal.SIGTERM, lambda *a: (e.kill_running_commands(), os._exit(143)))
        e._exec_process('{SERVER} {port} & sleep 60', timeout=50, shell=True)
    """)
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "config.txt").write_text(f"project_root={tmp_path}\nallowed_paths=/\n")
    env = {**os.environ, "AGENT8088_HOME": str(home), "AGENT8088_CONFIG": str(tmp_path / "config.txt"),
           "AGENT8088_DISPOSABLE_CONTAINER": "1", "AGENT8088_SANDBOX": "local", "PYTHONPATH": SRC}
    run = subprocess.Popen([sys.executable, "-c", code], env=env)
    try:
        assert _wait(lambda: _up(port), 40)
        run.send_signal(signal.SIGTERM)
        assert run.wait(timeout=15) == 143
    finally:
        if run.poll() is None:
            run.kill()
    for _ in range(3):
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).status == 200
