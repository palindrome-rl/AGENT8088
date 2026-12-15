"""One snapshot of everything the phone shows: agents, providers, models, commands.

`GET /hub/sync` returns the snapshot, `GET /hub/events` is a long poll that
answers the moment its `rev` changes. The snapshot is rebuilt every 3 s
(agents, status, providers) and every 15 s (model lists) while a phone is
waiting or has synced in the last two minutes; otherwise nothing is polled.

Model lists are the union of what the engine says and what the provider's own
`/models` endpoint says right now. That direct read never carries a key: it is
made only for a provider that needs none, or whose address is on this computer
or the local network.

The wire contract is docs/mobile/CONTRACT-V4-SECURE.md, section C.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, env, netinfo
from .hub import DEFAULT_ID

FAST_SECONDS = 3.0        # agents, status, providers
SLOW_SECONDS = 6.0        # model lists, commands, engine config
ACTIVE_SECONDS = 120.0    # keep refreshing this long after the last sync
STALE_RETRY_SECONDS = 300.0  # how often the engine is asked again for a list that failed
DIRECT_TIMEOUT = 3.0
MAX_WAIT = 25.0
_VOLATILE = frozenset({"busy", "created_at"})
_DIRECT_LIMIT = 2 * 1024 * 1024
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a model list never needs to follow one
        return None


_NO_PROXY_NO_REDIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_PLAIN_NO_REDIRECT = urllib.request.build_opener(_NoRedirect())


def compute_rev(snapshot: dict) -> str:
    """First 16 hex digits of SHA-256 over the canonical JSON of the snapshot
    without `rev` and without volatile fields."""

    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in _VOLATILE and k != "rev"}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    canonical = json.dumps(strip(snapshot), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def read_models_directly(base_url: str, timeout: float = DIRECT_TIMEOUT) -> list[str] | None:
    """Model ids from `<base_url>/models`, asked without any credential.
    None when the server does not answer with a list."""
    try:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        url = base_url.rstrip("/") + "/models"
        request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "agent8088-mobile-bridge"})
        opener = _NO_PROXY_NO_REDIRECT if netinfo.is_local_host(parts.hostname) else _PLAIN_NO_REDIRECT
        with opener.open(request, timeout=timeout) as reply:
            if reply.status != 200:
                return None
            raw = reply.read(_DIRECT_LIMIT + 1)
        if len(raw) > _DIRECT_LIMIT:
            return None
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - down, slow, not JSON: simply no live list
        return None
    rows = data.get("data") if isinstance(data, dict) else data
    if rows is None and isinstance(data, dict):
        rows = data.get("models")
    if not isinstance(rows, list):
        return None
    ids: list[str] = []
    for row in rows:
        model_id = row if isinstance(row, str) else (
            (row.get("id") or row.get("name") or row.get("model")) if isinstance(row, dict) else None)
        if isinstance(model_id, str) and model_id.strip() and len(model_id) <= 300 \
                and model_id not in ids:
            ids.append(model_id.strip())
    return ids


def direct_read_allowed(base_url: str, api_key_env: str) -> bool:
    """The bridge may ask a provider itself only when no key is involved: the
    provider needs none, or it is a server on this computer / the local network."""
    if not base_url:
        return False
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    if not host:
        return False
    return not (api_key_env or "").strip() or netinfo.is_local_host(host)


def _capabilities(listed: bool) -> dict:
    return {"text": "yes" if listed else "unknown", "tools": "unknown",
            "image": "unknown", "audio": "unknown"}


def _names_set(path: Path) -> set[str]:
    """The names in a NAME=value file that have a non-empty value. Values are
    looked at only to tell empty from set; none is kept or returned."""
    names = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if value.strip():
                names.add(name.strip())
    except OSError:
        pass
    return names


def key_available(provider_id: str, api_key_env: str, config_path: str) -> bool:
    """Whether the engine can find a key for a provider it reports nothing about.

    The engine's /api/providers says has_key only for its built-in providers, so a
    custom one (provider.<name>.* in config.txt) used to be reported keyless the
    moment it named an api_key_env - and the phone said its models would not
    answer while they did. This looks where the engine itself looks
    (_provider_api_key): the .env key store next to config.txt, an api_key line in
    config.txt, then the environment, which engines inherit from this process.
    Only names are checked; no key value is kept or sent anywhere.
    """
    if not api_key_env:
        return True
    if config_path:
        config = Path(config_path)
        if api_key_env in _names_set(config.parent / ".env"):
            return True
        if f"provider.{provider_id}.api_key" in _names_set(config):
            return True
    return bool(os.environ.get(api_key_env))


def merge_models(engine_list, direct: list[str] | None, configured: list[str]) -> tuple[list[dict], str, str]:
    """(models, list_state, list_reason): engine list, then the direct read,
    then configured names; de-duplicated in that order."""
    models: list[dict] = []
    index: dict[str, dict] = {}
    stale = True
    reason = "the engine did not answer"
    if isinstance(engine_list, dict):
        stale = bool(engine_list.get("stale"))
        reason = str(engine_list.get("reason") or "") if stale else ""
        for model_id in engine_list.get("models") or []:
            if isinstance(model_id, dict):
                model_id = model_id.get("id") or model_id.get("name")
            if not isinstance(model_id, str) or not model_id or model_id in index:
                continue
            entry = {"id": model_id, "available": "unknown" if stale else "yes", "source": "engine",
                     "capabilities": _capabilities(True)}
            index[model_id] = entry
            models.append(entry)
    for model_id in direct or []:
        if model_id in index:
            index[model_id]["available"] = "yes"  # the server itself lists it right now
            continue
        entry = {"id": model_id, "available": "yes", "source": "live",
                 "capabilities": _capabilities(True)}
        index[model_id] = entry
        models.append(entry)
    for model_id in configured:
        if not model_id or model_id in index:
            continue
        entry = {"id": model_id, "available": "unknown", "source": "configured",
                 "capabilities": _capabilities(False)}
        index[model_id] = entry
        models.append(entry)
    return models, ("stale" if stale else "live"), reason


class SyncService:
    def __init__(self, hub, security):
        self.hub = hub
        self.security = security
        self._lock = threading.Lock()            # snapshot + bookkeeping
        self._changed = threading.Condition(self._lock)
        self._refresh_lock = threading.Lock()    # one rebuild at a time
        self._snapshot: dict | None = None
        self._last_fast = 0.0
        self._last_slow = 0.0
        self._last_use = 0.0
        self._waiters = 0
        self._force = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Two pools on purpose: an agent's job waits for its providers' jobs, so
        # sharing one pool could leave every worker waiting for a free worker.
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4,
                                                           thread_name_prefix="bridge-sync-agent")
        self._list_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8,
                                                                thread_name_prefix="bridge-sync-list")
        # slow data, kept between fast refreshes
        self._configs: dict[str, dict] = {}                 # agent -> /api/config
        self._commands: dict[str, list] = {}                # agent -> commands
        self._lists: dict[tuple[str, str], dict] = {}       # (agent, provider) -> lists
        self._engine_version: str | None = None
        self._version_thread = threading.Thread(target=self._read_engine_version, daemon=True)
        self._version_thread.start()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="bridge-sync-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._changed:
            self._changed.notify_all()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._list_pool.shutdown(wait=False, cancel_futures=True)

    def _read_engine_version(self) -> None:
        try:
            self._engine_version = env.agent_version(self.hub.exe) or ""
        except Exception:  # noqa: BLE001
            self._engine_version = ""

    def engine_version(self, wait: float = 0.0) -> str:
        if self._engine_version is None and wait > 0:
            self._version_thread.join(timeout=wait)
        return self._engine_version or ""

    def poke(self) -> None:
        """Something changed through the hub: rebuild soon instead of at the next tick."""
        self._force = True

    def _loop(self) -> None:
        while not self._stop.wait(0.25):
            now = time.monotonic()
            with self._lock:
                active = self._waiters > 0 or (now - self._last_use) < ACTIVE_SECONDS
                due = self._force or (now - self._last_fast) >= FAST_SECONDS
            if not active or not due:
                continue
            self._force = False
            try:
                self._refresh()
            except Exception as e:  # noqa: BLE001 - never let the loop die
                env.log(f"sync: refresh failed: {type(e).__name__}: {e}")
                with self._lock:
                    self._last_fast = time.monotonic()

    # ------------------------------------------------------------ public

    def snapshot(self) -> dict:
        """The current snapshot, rebuilt first when it is older than 3 s."""
        with self._lock:
            self._last_use = time.monotonic()
            fresh = (self._snapshot is not None
                     and time.monotonic() - self._last_fast < FAST_SECONDS
                     and time.monotonic() - self._last_slow < SLOW_SECONDS + FAST_SECONDS)
            if fresh:
                return self._snapshot
        return self._refresh(only_if_older_than=FAST_SECONDS)

    def wait(self, since: str | None, seconds: float) -> dict:
        """Long poll: {"rev", "changed"}."""
        seconds = min(max(seconds, 0.0), MAX_WAIT)
        current = self.snapshot()["rev"]
        if not since or current != since:
            return {"rev": current, "changed": True}
        deadline = time.monotonic() + seconds
        with self._changed:
            self._waiters += 1
            try:
                while not self._stop.is_set():
                    current = self._snapshot["rev"] if self._snapshot else current
                    if current != since:
                        return {"rev": current, "changed": True}
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._changed.wait(min(remaining, 1.0))
            finally:
                self._waiters -= 1
                self._last_use = time.monotonic()
        return {"rev": current, "changed": False}

    # ------------------------------------------------------------ building

    def _refresh(self, only_if_older_than: float = 0.0) -> dict:
        with self._refresh_lock:
            with self._lock:
                age = time.monotonic() - self._last_fast
                slow = (time.monotonic() - self._last_slow) >= SLOW_SECONDS
                if (self._snapshot is not None and only_if_older_than and age < only_if_older_than
                        and not slow):
                    return self._snapshot  # someone else rebuilt it while we waited
            snapshot = self._build(slow)
            now = time.monotonic()
            with self._changed:
                previous = self._snapshot["rev"] if self._snapshot else None
                self._snapshot = snapshot
                self._last_fast = now
                if slow:
                    self._last_slow = now
                if previous != snapshot["rev"]:
                    self._changed.notify_all()
            return snapshot

    def _build(self, slow: bool) -> dict:
        engine = {"available": False, "version": self.engine_version(wait=8.0), "error": ""}
        agents: list[dict] = []
        catalog: dict[str, dict] = {}
        try:
            agents = self.hub.list_agents()
        except Exception as e:  # noqa: BLE001
            engine["error"] = f"the agent list could not be read: {e}"
        main = next((a for a in agents if a.get("id") == DEFAULT_ID), None)
        if main is not None:
            if main.get("state") == "running":
                engine["available"] = True
            elif not engine["error"]:
                engine["error"] = main.get("error") or f"the Agent8088 engine is {main.get('state')}"
        elif not engine["error"]:
            engine["error"] = "the Agent8088 engine is not available"
        running = [a for a in agents if a.get("state") == "running"]
        for agent, entry in zip(running, self._map(lambda a: self._catalog_entry(a, slow), running)):
            if entry is not None:
                catalog[agent["id"]] = entry
            elif agent.get("id") == DEFAULT_ID:
                engine["available"] = False
                engine["error"] = engine["error"] or "the Agent8088 engine is not answering"
        live_ids = {a["id"] for a in running}
        for cache in (self._configs, self._commands):
            for agent_id in [k for k in cache if k not in live_ids]:
                cache.pop(agent_id, None)
        for key in [k for k in self._lists if k[0] not in live_ids]:
            self._lists.pop(key, None)
        snapshot = {
            "hub": 2, "version": __version__, "bridge_id": self.security.bridge_id,
            "name": self.security.name, "rev": "",
            "addresses": self.security.addresses(), "default_agent": DEFAULT_ID,
            "engine": engine, "agents": agents, "catalog": catalog,
        }
        snapshot["rev"] = compute_rev(snapshot)
        return snapshot

    def _map(self, function, items: list, pool=None) -> list:
        if len(items) <= 1:
            return [function(item) for item in items]
        try:
            return list((pool or self._pool).map(function, items))
        except RuntimeError:  # the pool is shut down: the bridge is stopping
            return [None for _ in items]

    def _server_of(self, agent_id: str):
        try:
            return self.hub._get(agent_id).server
        except Exception:  # noqa: BLE001 - deleted meanwhile
            return None

    def _catalog_entry(self, agent: dict, slow: bool) -> dict | None:
        agent_id = agent["id"]
        server = self._server_of(agent_id)
        if server is None:
            return None
        providers = server.api("/api/providers", timeout=3.0)
        if not isinstance(providers, dict):
            return None
        active_provider = str(agent.get("provider") or providers.get("active") or "")
        active_model = str(agent.get("model") or "")
        mode = str(agent.get("permission_mode") or "")
        configured = [str(p) for p in (providers.get("configured") or []) if isinstance(p, str)]
        if active_provider and active_provider not in configured:
            configured.append(active_provider)

        need_slow = slow or agent_id not in self._configs \
            or any((agent_id, p) not in self._lists for p in configured)
        if need_slow:
            config = server.api("/api/config", timeout=3.0)
            if isinstance(config, dict):
                self._configs[agent_id] = config
            commands = server.api("/api/commands", timeout=3.0)
            if isinstance(commands, list):
                self._commands[agent_id] = [
                    {"name": str(c.get("name") or ""), "description": str(c.get("description") or "")}
                    for c in commands if isinstance(c, dict) and c.get("name")]
        config = self._configs.get(agent_id) or {}
        details_all = providers.get("details") if isinstance(providers.get("details"), dict) else {}
        config_providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}

        described = []
        for provider_id in configured:
            details = details_all.get(provider_id) if isinstance(details_all.get(provider_id), dict) else {}
            profile = config_providers.get(provider_id) \
                if isinstance(config_providers.get(provider_id), dict) else {}
            base_url = str(profile.get("base_url") or details.get("base_url") or "")
            if not base_url and provider_id == config.get("active_provider"):
                base_url = str(config.get("model_base_url") or "")
            api_key_env = str(profile.get("api_key_env") if "api_key_env" in profile
                              else details.get("api_key_env") or "")
            default_model = str(profile.get("model") or details.get("default_model") or "")
            has_key = bool(details["has_key"]) if "has_key" in details \
                else key_available(provider_id, api_key_env, str(config.get("config_path") or ""))
            described.append({"id": provider_id,
                              "label": str(details.get("label") or profile.get("label") or provider_id),
                              "has_key": has_key, "default_model": default_model,
                              "base_url": base_url, "api_key_env": api_key_env})

        if need_slow:
            for info, lists in zip(described, self._map(
                    lambda info: self._read_lists(agent_id, server, info), described,
                    pool=self._list_pool)):
                if lists is not None:
                    self._lists[(agent_id, info["id"])] = lists

        out = []
        for info in described:
            lists = self._lists.get((agent_id, info["id"])) or {}
            wanted = [info["default_model"]]
            if info["id"] == active_provider:
                wanted.append(active_model)
            models, list_state, list_reason = merge_models(lists.get("engine"), lists.get("direct"), wanted)
            out.append({"id": info["id"], "label": info["label"], "configured": True,
                        "has_key": info["has_key"], "active": info["id"] == active_provider,
                        "default_model": info["default_model"], "models": models,
                        "list_state": list_state, "list_reason": list_reason})
        modes = ["readonly", "full-auto"] + (["plan-only"] if mode == "plan-only" else [])
        return {"active": {"provider": active_provider, "model": active_model, "permission_mode": mode},
                "providers": out, "commands": list(self._commands.get(agent_id) or []), "modes": modes}

    def _read_lists(self, agent_id: str, server, info: dict) -> dict | None:
        """The engine's list and the direct read for one provider."""
        previous = self._lists.get((agent_id, info["id"])) or {}
        now = time.monotonic()
        direct = None
        if direct_read_allowed(info["base_url"], info["api_key_env"]):
            direct = read_models_directly(info["base_url"])
        engine_list = previous.get("engine")
        failed_at = previous.get("engine_failed_at")
        # A listing that fails makes the engine wait on a dead server (and the
        # engine does nothing else meanwhile), so a failed one is not repeated
        # every 15 s: only after a pause, or once the bridge's own read shows
        # that the server is back.
        if (failed_at is None or now - failed_at >= STALE_RETRY_SECONDS
                or (direct is not None and previous.get("direct") is None)):
            answer = server.api(f"/api/models/{info['id']}", timeout=8.0)
            if isinstance(answer, dict) and isinstance(answer.get("models"), list):
                engine_list = {"models": answer["models"], "stale": bool(answer.get("stale")),
                               "reason": str(answer.get("reason") or "")}
                failed_at = now if engine_list["stale"] else None
            else:
                engine_list = None
                failed_at = now
        return {"engine": engine_list, "engine_failed_at": failed_at, "direct": direct}
