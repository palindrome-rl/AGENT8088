"""Semantic memory recall on a default install.

`agent8088 --embeddings-setup` starts an installed Ollama that is not running,
offers to install Ollama when it is missing (never without a yes), and pulls
the embedding model. /doctor and the runtime warning point at it, and both
installers do the same steps.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent8088 import embeddings_setup as es

ROOT = Path(__file__).resolve().parents[1]
LOCAL = "http://localhost:11434"


class _Fake:
    """An Ollama that is down until started, and has the model once pulled."""

    def __init__(self, monkeypatch, *, up=False, installed=True, has_model=False,
                 installs=True):
        self.up = up
        self.installed = installed
        self.has_model = has_model
        self.installs = installs
        self.started = []
        self.ran = []
        self.pulled = []
        monkeypatch.setattr(es, "daemon_up", lambda host, timeout=3.0: self.up)
        monkeypatch.setattr(es, "ollama_executable",
                            lambda: "/opt/ollama" if self.installed else None)
        monkeypatch.setattr(es, "start_daemon", self._start)
        monkeypatch.setattr(es, "wait_for_daemon", lambda host, seconds=0: self.up)
        monkeypatch.setattr(es, "model_present", lambda model, host: self.has_model)
        monkeypatch.setattr(es, "install_command", lambda: ["ollama-installer"])
        monkeypatch.setattr(es.subprocess, "run", self._run)
        monkeypatch.setattr(es.local_models, "pull_model", self._pull)

    def _start(self, executable, host=""):
        self.started.append(executable)
        self.up = True

    def _run(self, command, timeout=None):
        self.ran.append(command)
        self.installed = self.installs

    def _pull(self, model, host=None, timeout=0):
        self.pulled.append(model)
        self.has_model = True
        return "success"


def _run(**kwargs):
    lines = []
    code = es.run("nomic-embed-text", kwargs.pop("host", LOCAL), out=lines.append, **kwargs)
    return code, "\n".join(lines)


def test_starts_an_installed_ollama_that_is_not_running_then_pulls(monkeypatch):
    fake = _Fake(monkeypatch, up=False, installed=True)
    code, text = _run(interactive=False)
    assert code == 0
    assert fake.started == ["/opt/ollama"]
    assert fake.pulled == ["nomic-embed-text"]
    assert fake.ran == []
    assert "Semantic recall is on" in text


def test_missing_ollama_is_never_installed_without_a_yes(monkeypatch):
    fake = _Fake(monkeypatch, installed=False)
    code, text = _run(interactive=False)
    assert code == 1
    assert fake.ran == [] and fake.pulled == []
    assert "Ollama is not installed" in text
    assert "agent8088 --embeddings-setup" in text


def test_missing_ollama_declined_at_the_prompt(monkeypatch):
    fake = _Fake(monkeypatch, installed=False)
    asked = []
    code, _ = _run(interactive=True, ask=lambda q: asked.append(q) or "")
    assert code == 1 and asked and fake.ran == []


def test_missing_ollama_installed_on_yes_then_started_and_pulled(monkeypatch):
    fake = _Fake(monkeypatch, installed=False)
    code, text = _run(interactive=True, ask=lambda q: "y")
    assert code == 0
    assert fake.ran == [["ollama-installer"]]
    assert fake.started == ["/opt/ollama"]
    assert fake.pulled == ["nomic-embed-text"]


def test_install_true_skips_the_question(monkeypatch):
    fake = _Fake(monkeypatch, installed=False)
    code, _ = _run(install=True, interactive=False,
                   ask=lambda q: pytest.fail("must not ask"))
    assert code == 0 and fake.ran


def test_failed_install_names_the_download_page(monkeypatch):
    fake = _Fake(monkeypatch, installed=False, installs=False)
    code, text = _run(install=True)
    assert code == 1 and fake.started == []
    assert es.OLLAMA_DOWNLOAD_URL in text


def test_remote_ollama_down_is_not_started_here(monkeypatch):
    fake = _Fake(monkeypatch, up=False)
    code, text = _run(host="http://10.0.0.5:11434", interactive=False)
    assert code == 1 and fake.started == [] and fake.ran == []
    assert "10.0.0.5" in text


def test_running_with_model_does_nothing(monkeypatch):
    fake = _Fake(monkeypatch, up=True, has_model=True)
    code, text = _run()
    assert code == 0 and fake.started == [] and fake.pulled == []
    assert "Semantic recall is on" in text


# --- /doctor -----------------------------------------------------------------

def _doctor(monkeypatch, *, installed):
    from agent8088 import cli, local_models

    def down(*_a, **_k):
        raise local_models.OllamaError("not running")

    monkeypatch.setattr(cli.A, "MEMORY_EMBED_PROVIDER", "ollama", raising=False)
    monkeypatch.setattr(cli.A.local_models, "list_installed_models", down)
    monkeypatch.setattr(es, "ollama_executable", lambda: "/opt/ollama" if installed else None)
    return cli._doctor_embed_check()


def test_doctor_reports_a_stopped_ollama_with_the_setup_fix(monkeypatch):
    [check] = _doctor(monkeypatch, installed=True)
    assert "not running" in str(check)
    assert "embeddings_setup" in str(check)


def test_doctor_reports_missing_ollama_as_optional(monkeypatch):
    [check] = _doctor(monkeypatch, installed=False)
    assert "not installed" in str(check) and "embeddings_setup" in str(check)


def test_doctor_repair_and_flag_are_registered():
    from agent8088 import cli
    assert "embeddings_setup" in cli._DOCTOR_REPAIRS
    source = (ROOT / "src/agent8088/cli.py").read_text(encoding="utf-8")
    assert '"--embeddings-setup"' in source and "run_embeddings_setup()" in source


def test_runtime_warning_names_embeddings_setup_not_memory_setup():
    from agent8088 import capabilities
    from agent8088.memory.embed import Embedder

    embedder = Embedder(lambda: None, "nomic-embed-text", provider="ollama")
    embedder._last_error = "no embedding service is listening at localhost:11434"
    embedder._report(False)
    entry = capabilities.get(capabilities.MEMORY_EMBED)
    assert "--embeddings-setup" in entry.fix
    assert "--memory-setup" not in entry.fix


# --- install.sh --------------------------------------------------------------

def _bash():
    if sys.platform == "win32":
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        return str(git_bash) if git_bash.exists() else None
    return shutil.which("bash")


BASH = _bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="bash is unavailable")


def _sh_function(name):
    source = (ROOT / "install.sh").read_text(encoding="utf-8")
    match = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{.*?^\}}$", source)
    assert match, name
    return match.group(0)


_SH_STUBS = """
log_info() { echo "INFO $*"; }
log_success() { echo "OK $*"; }
log_warn() { echo "WARN $*"; }
record_skip() { echo "SKIP $1 | $3"; }
warn_stage() { echo "WARNSTAGE $3"; }
run_with_timeout() { shift; "$@"; }
_can_prompt() { return 1; }
EMBED_MODEL=nomic-embed-text
T_OLLAMA_CHECK=5; T_OLLAMA_PULL=5; T_OLLAMA_INSTALL=5
"""


def _sh(body, tmp_path, env=None, path_dirs=()):
    script = _SH_STUBS + "\n".join(_sh_function(n) for n in (
        "resolve_ollama_choice", "start_ollama_daemon", "install_embedding_model")) + "\n" + body
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT8088_INSTALL_")}
    run_env.pop("CI", None)
    # Only the fake bin dir and the shell's own tools: a real ollama must not be found.
    base_path = "/usr/bin:/bin"
    run_env["PATH"] = ":".join([*path_dirs, base_path])
    run_env.update(env or {})
    result = subprocess.run([BASH, "-c", script], capture_output=True, text=True,
                            env=run_env, cwd=tmp_path, timeout=120)
    return result.stdout + result.stderr


@needs_bash
def test_sh_unattended_never_installs_ollama(tmp_path):
    out = _sh('echo "CHOICE=$(resolve_ollama_choice)"', tmp_path)
    assert "CHOICE=false" in out
    out = _sh('echo "CHOICE=$(resolve_ollama_choice)"', tmp_path,
              env={"AGENT8088_INSTALL_OLLAMA": "1"})
    assert "CHOICE=true" in out
    out = _sh('OLLAMA_CHOICE=true; echo "CHOICE=$(resolve_ollama_choice)"', tmp_path)
    assert "CHOICE=true" in out


@needs_bash
def test_sh_missing_ollama_is_skipped_with_the_fix(tmp_path):
    out = _sh('install_embedding_model; echo "RECALL=$SEMANTIC_RECALL"', tmp_path)
    assert "SKIP Semantic recall (Ollama)" in out
    assert "agent8088 --embeddings-setup" in out
    assert "RECALL=off" in out


def _fake_ollama(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    fake = bin_dir / "ollama"
    fake.write_text(f"""#!/bin/sh
echo "$@" >> '{tmp_path.as_posix()}/calls'
case "$1" in
  serve) touch '{state.as_posix()}.up'; exit 0 ;;
  list) [ -f '{state.as_posix()}.up' ] || exit 1
        [ -f '{state.as_posix()}.model' ] && echo "nomic-embed-text:latest  abc  274 MB"; exit 0 ;;
  pull) touch '{state.as_posix()}.model'; exit 0 ;;
esac
""", encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    return bin_dir


@needs_bash
def test_sh_starts_a_stopped_ollama_then_pulls(tmp_path):
    bin_dir = _fake_ollama(tmp_path)
    posix_bin = subprocess.run([BASH, "-c", f"cd '{bin_dir.as_posix()}' && pwd"],
                               capture_output=True, text=True).stdout.strip()
    out = _sh('install_embedding_model; sleep 1; echo "RECALL=$SEMANTIC_RECALL"', tmp_path,
              path_dirs=(posix_bin,))
    calls = (tmp_path / "calls").read_text()
    assert "serve" in calls and "pull nomic-embed-text" in calls, out
    assert "Ollama started" in out
    assert "RECALL=on" in out


# --- install.ps1 -------------------------------------------------------------

needs_windows = pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 is Windows-only")


def _ps_function(name):
    source = (ROOT / "install.ps1").read_text(encoding="utf-8")
    match = re.search(rf"(?ms)^function {re.escape(name)} \{{.*?^\}}$", source)
    assert match, name
    return match.group(0)


def _ps(body, env=None):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    script = "\n".join(_ps_function(n) for n in (
        "Read-OllamaConsent", "Install-Embedding-Model")) + "\n" + body
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT8088_INSTALL_")}
    run_env.pop("CI", None)
    run_env.update(env or {})
    result = subprocess.run([shell, "-NoProfile", "-Command", script], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", env=run_env,
                            timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


_PS_STUBS = """
$WithOllama = $false; $SkipOllama = $false; $NonInteractive = $true
$EmbedModel = "nomic-embed-text"
function Write-Info { param($m) Write-Output "INFO $m" }
function Register-SkippedStage { param($Label, $Reason, $Fix) Write-Output "SKIP $Label | $Fix" }
function Find-OllamaExecutable { return $null }
function Install-Ollama { Write-Host "INSTALLED"; return $false }
"""


@needs_windows
def test_ps_unattended_never_installs_ollama():
    out = _ps(_PS_STUBS + 'Write-Output "CHOICE=$(Read-OllamaConsent)"')
    assert "CHOICE=False" in out
    out = _ps(_PS_STUBS + 'Write-Output "CHOICE=$(Read-OllamaConsent)"',
              env={"AGENT8088_INSTALL_OLLAMA": "1"})
    assert "CHOICE=True" in out
    out = _ps(_PS_STUBS + '$WithOllama = $true; Write-Output "CHOICE=$(Read-OllamaConsent)"')
    assert "CHOICE=True" in out


@needs_windows
def test_ps_missing_ollama_is_skipped_with_the_fix():
    out = _ps(_PS_STUBS + 'Install-Embedding-Model; Write-Output "RECALL=$script:SemanticRecall"')
    assert "SKIP Semantic recall (Ollama)" in out
    assert "agent8088 --embeddings-setup" in out
    assert "INSTALLED" not in out
    assert "RECALL=off" in out


@needs_windows
def test_ps_consent_installs_ollama():
    out = _ps(_PS_STUBS + '$WithOllama = $true; Install-Embedding-Model')
    assert "INSTALLED" in out
    assert "SKIP Semantic recall (Ollama)" in out and "ollama.com/download" in out
