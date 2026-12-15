# Mobile bridge hub - wire contract (from Agent8088 Desktop hub v0.3)

> **0.4 note.** The bridge port now speaks TLS only and the shared pairing token is gone:
> phones pair with a one-time code and get their own device key, which is sent in the same
> `X-Agent8088-Token` header. Transport, pairing, device keys, rate limits, `/hub/sync`,
> `/hub/events`, the local admin listener and engine discovery are specified in
> **[CONTRACT-V4-SECURE.md](CONTRACT-V4-SECURE.md)**. Everything below stays valid for every
> `/hub/...` and `/a/<agent>/...` path, with these differences: wherever this document says
> "token" read "device key"; `GET /hub/info` answers `"hub": 2`, adds `"bridge_id"`, and its
> `addresses` are `https://`; an unknown key answers
> `401 {"error": "...", "code": "revoked"}`.

Everything the phone talks to. Shapes marked **verified** were observed on a live engine
(`AGENT8088-v1.3`, commit 5ec6ff7). Sections 0–4 describe the hub as built in the mobile
team's standalone bridge 0.3.0, now `src/agent8088/mobile/`. Section 6 lists engine behaviour
found while building it; docs/api/CHANGELOG.md lists what the engine has added since.

## 0. Auth and transport

- Every request carries `X-Agent8088-Token: <token>` (WebSocket also `?token=`;
  `Authorization: Bearer <token>` is accepted too). Missing or wrong token:
  `401 {"error": "pairing token required"}`. The token never reaches an engine.
- One HTTP request per TCP connection: the bridge adds `Connection: close` to proxied
  requests and to its own responses, reads only the first request on a connection and drops
  anything sent after it. (A keep-alive connection reused for another agent's path would
  otherwise reach the wrong engine.) WebSocket upgrades are spliced as before.
- Request bodies pass through unchanged (Content-Length and chunked; verified with 360 KB
  uploads). `Host` is rewritten to the loopback engine, `Origin` is dropped.
- Timeouts: 15 s to send the request head (then the connection is dropped without an
  answer), 60 s of silence while a body uploads, 900 s of silence while an engine works on
  an answer. WebSockets have no bridge timeout.
- All hub responses are JSON, `Content-Type: application/json`, `Cache-Control: no-store`.
- Errors: `{"error": "<human readable>"}` with 400 (bad input), 404 (unknown agent or hub
  path), 405 (wrong method on a hub path), 409 (conflict: duplicate, busy, default agent),
  413 (hub request body over 256 KB), 431 (headers over 64 KB), 500 (the hub could not do
  it: e.g. a persona when the engine's base prompt is missing, or a folder that cannot be
  moved), 502 (the agent's engine did not start; the message says why), 503 (the desktop
  app is shutting down), 504 (the engine is still starting after 90 s).

## 1. Hub endpoints (answered by the bridge itself)

### GET /hub/info
```json
{"hub": 1, "version": "0.3.0", "name": "MY-PC", "platform": "Windows",
 "addresses": ["http://192.168.100.50:8188", "http://100.101.102.103:8188"],
 "default_agent": "main",
 "agents": [AgentSummary, ...]}
```
`"hub": 1` is how the app tells a hub from an old bridge (an old bridge forwards the path to
the engine, which answers with HTML). `version` is the bridge's version. `addresses`
is the same list, in the same order, as `urls` in the pairing payload (§3). `platform` is
Python's `platform.system()`: `Windows`, `Darwin` or `Linux`.

### AgentSummary
```json
{"id": "main", "name": "Agent8088", "persona": "", "is_default": true,
 "provider": "ollama", "model": "qwen3:14b", "permission_mode": "readonly",
 "state": "running", "busy": false, "error": "", "created_at": 1794694000.0}
```
Exactly these eleven fields.
- `id`: `[a-z0-9][a-z0-9-]{0,31}`, unique, never changes.
- `state`: `"running" | "starting" | "stopped" | "failed"`. `failed` means the last start
  did not work or the engine died; the next use tries again.
- `error`: the reason, only when `state` is `"failed"`; otherwise `""`.
- `busy`: true while the engine reports a running chat turn, or any durable task that is
  queued or running (tasks orphaned by an earlier engine process are not counted). False
  when the agent is not running.
- `provider` / `model` / `permission_mode`: live from the engine when running, else from the
  agent's config.txt.
- `permission_mode`: `"readonly" | "full-auto" | "plan-only"` (`plan-only` only ever appears
  live; a stopped agent reports its saved default).
- `created_at`: seconds since 1970 as a float (for `main`: when the hub first ran).

### GET /hub/agents
→ `[AgentSummary, ...]`, default agent first, then by `created_at`.

### GET /hub/agents/{id}
→ `200 {"agent": AgentSummary}`; 404 unknown id. (Added while building; handy for polling.)

### POST /hub/agents
Body: `{"name": "Researcher", "persona": "…", "provider": "ollama", "model": "qwen3:8b",
"permission_mode": "full-auto", "copy_keys": true}`. Only `name` is required.
- `name`: 1–60 characters, one line. The id is made from it: lower-cased, every run of
  characters outside `a-z0-9` becomes `-`, cut to 32. A name with no Latin letter or digit
  (for example `研究者`) gets a generated id `agent-xxxxxxx`; a name Windows reserves as a
  folder (`con`, `nul`, `aux`, `prn`, `com1`…, `lpt1`…) gets an `agent-` prefix.
- `persona`: up to 8000 characters.
- `provider`/`model` omitted → inherit the default agent's. An unknown `provider` → 400
  (checked against the default engine's provider list).
- `permission_mode` omitted → `"full-auto"` (the engine's own default). Only `"readonly"`
  and `"full-auto"` can be an agent's saved mode; `"plan-only"` here → 400.
- `copy_keys` (default true, must be a boolean): copy the default agent's `.env` key store
  beside the new config.
→ `201 {"agent": AgentSummary}` (state `"stopped"`; it starts on first use).
Errors: 400 empty/invalid name, bad field type or unknown mode/provider; 409 an agent (or a
folder) with that id already exists; 500 a persona was given but the engine's base prompt
could not be found (nothing is created).

### PATCH /hub/agents/{id}
Body: any of `name`, `persona`, `provider`, `model`, `permission_mode` (none of them → 400).
- `provider`+`model` (or `model` alone, which keeps the current provider): applied live
  through the engine's `/api/model/switch` when running (which also persists it), else
  written to config.txt. If the engine refuses → 400 with its message.
- `permission_mode`: `readonly` / `full-auto` are applied live through `/api/mode` when
  running AND written to config.txt (`default_permission_mode=`), because the engine does
  not persist it. `plan-only` is applied live only, never saved; on an agent that is not
  running → 409.
- `name`: saved; no restart, allowed while busy.
- `persona`: if the agent is running and busy → `409 {"error": "agent is busy"}` and
  nothing changes. Otherwise it is saved and the system file regenerated; a running engine
  is stopped right away (state `"stopped"`) and starts again on next use. For the default
  agent the hub restarts the engine immediately instead and answers once it is back (up to
  90 s), because the bridge exits when the default engine is down.
→ `200 {"agent": AgentSummary}`.

### DELETE /hub/agents/{id}
Stops the engine (even when busy or still starting) and moves the agent's folder to
`agents/.trash/<id>-<YYYYmmdd-HHMMSS>` (nothing is erased, including a copied key store).
Default agent → 409. → `200 {"ok": true}`. 500 if the folder could not be moved (the agent
then stays listed, stopped).

### POST /hub/agents/{id}/start[?wait=SECONDS]
Starts the engine if needed. With `wait` (max 120) blocks until running or failed. Without
it the call returns at once (state is usually `"starting"`). `wait` not a number → 400.
→ `200 {"agent": AgentSummary}`.

### POST /hub/agents/{id}/stop
→ `200 {"agent": AgentSummary}`; 409 if busy, unless `?force=1` (which also ends an engine
that is still starting). The default agent cannot be stopped (always 409): it lives as long
as the bridge.

## 2. Routing to an agent's engine

- `/a/{id}/<rest>` → that agent's engine at `/<rest>` (query string kept, token stripped).
  The engine is started on demand; the request waits up to 90 s for it. A WebSocket
  handshake waits the same way, so on a slow computer call
  `POST /hub/agents/{id}/start?wait=…` first rather than rely on the handshake timeout.
- Any other path not under `/hub/` → the default agent (so app v0.1 keeps working).
- Unknown id → `404 {"error": "unknown agent: <id>"}`. Engine could not start → 502 with
  the reason (also shown as `error` in the AgentSummary).
- Several requests at once for a stopped agent start exactly one engine.

## 3. Pairing payload (QR and pairing page)

```json
{"v": 2, "name": "MY-PC", "url": "http://192.168.100.50:8188",
 "urls": ["http://192.168.100.50:8188", "http://100.101.102.103:8188"], "token": "…"}
```
`url` stays for app v0.1 and always equals `urls[0]`. `urls` lists every address worth
trying: home/office network addresses first (10/8, 172.16/12, 192.168/16; the default
route's address leads), then Tailscale / CGNAT (100.64.0.0/10), then anything else
configured on an interface. Loopback and link-local addresses are never listed; virtual
host-only adapters (Hyper-V/WSL `vEthernet`, Docker, VirtualBox, VMware) are left out when
`psutil` is importable (it is an engine dependency, so normally yes).

## 4. Agent layout on disk (bridge home: see docs/mobile/README.md)

```
agents.json                       registry: {"version": 1, "agents": [ ... ]}
agents/<id>/workspace/config.txt  copy of the default agent's config with overrides
agents/<id>/workspace/.env        optional copy of the default agent's key store
agents/<id>/home/                 AGENT8088_HOME for that engine (sessions, memory, logs)
agents/<id>/system.md             base prompt + "\n\n## Persona\n…" (only with a persona)
agents/<id>/engine.log            that engine's output
agents/main/system.md             only while the default agent has a persona
agents/.trash/                    deleted agents
agents.unreadable-<stamp>.json    a registry that could not be parsed (set aside, not overwritten)
```
The default agent `main` keeps using `state.json`'s workspace and the user's normal engine
home (no AGENT8088_HOME), so existing chats and memory stay where they are. Its config.txt
is only touched when the phone changes its mode, model or persona; removing the persona
puts `system_file=` back exactly as it was.

What a new agent's config.txt inherits: every line of the default agent's config, except
that `default_permission_mode`, the model, and `system_file` are set as asked;
`task_db_path` is dropped (two engines must not share a task database); relative
`system_file` / `tools_file` / `user_file` / `banner_file` paths are made absolute. The
environment variables `AGENT8088_CONFIG` and `AGENT8088_PERMISSION` are not passed to extra
agents' engines (either would override every agent's own settings). A copied `.env` is made
private to the user (0600; on Windows the same `icacls` steps the engine uses).

The persona's base prompt is the default agent's own `system_file` if it sets one, else the
engine's packaged `system.md`. `agents/<id>/system.md` is rewritten before every engine
start, so it follows engine updates.

Verified engine facts this relies on:
- `AGENT8088_HOME` isolates sessions/logs per process; two engines run side by side.
- `system_file=<path>` in config.txt replaces the base prompt; text appended to the packaged
  `system.md` reaches the model. Paths with spaces work; the value is read verbatim after
  `=` (so Windows backslashes are fine).
- The `.env` key store is read from the folder that holds config.txt.
- `/api/model/switch` rewrites `default_provider` and `provider.<p>.model` in config.txt.
- `/api/mode` changes the mode in memory only.
- A saved `default_permission_mode=plan-only` is not honoured at start (the engine falls
  back to `readonly`).

## 5. Engine API used by the app (all through `/a/{id}/…`), **verified**

| Call | Shape |
| --- | --- |
| `GET /api/status` | `{model, provider, context_pct, permission_mode, session_name, session_id, running_session: {id,name}|null, last_usage, …}` |
| `GET /api/sessions` | `[{id, name, message_count, updated: "YYYY-MM-DD HH:MM", active, running}]` |
| `POST /api/sessions/new {name}` | `{ok, name, id}`; 409 if it exists |
| `POST /api/sessions/resume {name}` | `{ok, name, id, messages}`; 404 if missing |
| `PATCH /api/sessions/{name} {new_name}` · `DELETE /api/sessions/{name}` | rename / delete |
| `GET /api/history` | `{messages: [{role, content, …}], session_id, name, running, pending_approvals: [frame], …}` (the viewed chat) |
| `GET /api/providers` | `{configured: [..], builtins: [..], active, details: {<p>: {label, base_url, default_model, api_key_env, has_key}}}` |
| `GET /api/models/{provider}` | `{provider, models: [str], stale, offline, source, reason}`; 404 unknown provider |
| `POST /api/model/switch {provider, model}` | `{ok, provider, model}` |
| `POST /api/mode {mode}` | `{ok, mode}`; 400 for an unknown mode |
| `GET /api/skills` · `POST /api/skills/{name}/toggle {enable}` | `[{name, description, category, enabled, resources}]` |
| `GET /api/mcp` | `[{name, state, tools: [..], error}]` |
| `GET /api/schedules` | `{ok, detail, entries: [..]}` |
| `GET /api/memory/search?q=` | `{query, results: [..]}` |
| `GET /api/tasks[?include_cancelled=true]` | `[Task]` newest first |
| `POST /api/tasks {goal}` | `Task` (state `queued`) |
| `GET /api/tasks/{id}` | `Task` + `operations: [{id, tool, args_json, state, result, started_at, finished_at}]` |
| `POST /api/tasks/{id}/resume` · `/end` · `DELETE /api/tasks/{id}` | `Task` / `Task` / `{ok}`; 409 when not allowed |

`Task`: `{id, goal, workspace, state, slice_no, last_answer, error, created_at, updated_at,
trajectory_json, worker_active}`; `state` is one of `queued | running | paused | cancelling |
cancelled | completed`. A task finishes when the model's answer contains `TASK_COMPLETE`;
after 8 slices without it the task is `paused`. Tasks run without an approval channel, so in
`readonly` mode their writes are refused.

### WebSocket `/a/{id}/ws` — **verified**

Client → engine: `{"type":"chat","text","session_id"|null}`, `{"type":"interrupt"}`,
`{"type":"approval","id","approved":bool,"session_scope":bool}`.

Engine → client frames (each carries `session_id`): `spin {message, elapsed, tokens}`,
`token {kind, delta}`, `tool_calls {calls:[{name,args}]}`, `tool_start {name}`,
`tool_result {name, result}`, `escalation {id, tool_name, change_type, description}`,
`answer {text, usage:{seconds, tokens, context}}`, `session_saved {name}`,
`turn_complete`, `error {message}`, `notice {text, level}`, `interrupted`, `stream_reset`,
`plan_step`, `plan_approval`.

Approval flow as it really works: the blocked call comes back first as a `tool_result` whose
`result` starts with `ESCALATION_REQUEST` (fields separated by `\x1f`: marker, target mode,
change type, paths, reason), then the `escalation` frame. On approval the engine grants one
call and tells the **model** to repeat it; a second `tool_calls` / `tool_result` pair follows.
One chat turn at a time per engine: a second chat gets
`error "Another turn is already running…"`. A dropped socket stops its running turn.

Answers end with note paragraphs (`\n\n`-separated) such as `Verification: tested. …`,
`Verification: exercised. …`, `Verification note: …`, `Task-state note: …`,
`Not verified: …`, `Not completed: …`, and may start with `NOT VERIFIED: …`.

## 6. Engine behaviour found while building the hub (**verified** unless marked)

- **Schedules only fire on the default agent.** With `AGENT8088_HOME` set (every extra
  agent), the engine records a schedule in the home-local registry and says it was "not
  registered with" the OS scheduler, so it never runs. (Read in `engine.py`; not exercised.)
- **A task left by a stopped or crashed engine still looks alive.** After the engine process
  is gone, `GET /api/tasks` keeps reporting it as `state: "running"`, `worker_active: true`
  until someone calls `POST /api/tasks/{id}/resume` (which recovers it and continues).
  `worker_active` only means "a worker id is recorded", not "a worker is alive".
- **`queued` + `worker_active: true` means running.** From its second slice on, a task that
  is actively working reports `state: "queued"` (the engine sets it between slices and does
  not set it back).
- **WebSocket keep-alive:** the engine pings every 20 s and closes the socket 20 s after an
  unanswered ping. A phone app that is suspended therefore loses its socket after 20–40 s.
  Closing the socket interrupts that socket's chat turn, but the engine stays busy
  (`running_session` set) until the model call in flight returns.
- `/api/model/switch` with an empty `provider` and a `model` sets the legacy global
  `model_name` instead of the provider's model, so always send the provider (the hub's
  PATCH does this for you).
- `POST /api/attachments` takes the raw file as the body with an `X-Filename` header
  (25 MB, 5 per chat); it is not JSON.
