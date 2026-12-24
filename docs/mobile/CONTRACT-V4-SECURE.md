# Mobile bridge - secure pairing, device keys, sync (wire contract, from Agent8088 Desktop bridge 0.4)

Additions to docs/CONTRACT.md (which stays valid for every `/hub/...` and `/a/<agent>/...`
path). Bridge API version: `"hub": 2`. Nothing in the Agent8088 engine changes; the bridge
uses only the engine's existing loopback web API and read-only config discovery.

## A. Transport

- The mobile port (default 8188) speaks **TLS only**. The bridge owns a self-signed
  certificate (EC P-256, SAN = hostname, created on first start, kept in the bridge home as
  `bridge-cert.pem` / `bridge-key.pem`, key file user-only). It is *pinned*, not CA-verified:
  the phone learns its SHA-256 fingerprint from the QR code and accepts exactly that leaf.
- A connection whose first byte is not a TLS ClientHello (0x16) is a plain-HTTP client (an
  old app). It gets, in clear: `426 {"error": "this computer now requires the secure
  connection: update Agent8088 Mobile and scan the pairing code again", "hub": 2}` and is
  closed. No request is processed in clear.
- One request per connection, timeouts and body rules exactly as CONTRACT.md §0.

## B. Pairing

### QR / pairing payload (JSON, compact)
```json
{"v": 3, "name": "MY-PC", "id": "b_5f2c…(16 hex)", "urls": ["https://192.168.1.20:8188"],
 "fp": "<64 hex: SHA-256 of the certificate DER>", "pt": "<one-time pairing token>", "exp": 1795600000}
```
Never contains a device key, the legacy token, API keys or paths. `urls` never contains
loopback/link-local addresses; order = chosen interface first.

- `pt`: `secrets.token_urlsafe(24)`, lives 120 s, single use. At most one live token; making a
  new one cancels the old one. 5 wrong claims against a live token cancel it.
- `id`: the bridge instance id, random, created once, kept in state.json.

### POST /pair/claim  (TLS, no auth header)
Body `{"pairing_token": "...", "device_name": "Ace's iPhone", "device_id": "<client uuid, optional>"}`
- 200 `{"ok": true, "hub": 2, "bridge_id": "b_…", "name": "<host>", "device_id": "d_…",
  "device_key": "<secrets.token_urlsafe(32)>", "addresses": ["https://…"], "version": "0.4.0"}`
  The device key is shown once; the bridge stores only its SHA-256.
- 400 bad body · 403 `{"error": "this pairing code has expired or was already used: open the
  pairing page on the computer for a fresh one"}` (same answer for unknown / expired / used) ·
  429 rate limited.
- `device_name`: trimmed, control chars removed, ≤ 60 chars; empty → "iPhone".

### Auth after pairing
Unchanged header: `X-Agent8088-Token: <device_key>` (or `Authorization: Bearer`, or `?token=`
on WebSocket). The bridge compares SHA-256(key) to its device list (constant time). The legacy
shared `mobile_token` is **not accepted** any more. 401 body:
`{"error": "pairing token required"}` when missing; `{"error": "this phone is no longer paired
with this computer: scan the pairing code again", "code": "revoked"}` when the key is unknown.
`last_seen` (epoch) and `last_ip` are recorded per device (at most one state write a minute).

### Rate limits
Per remote IP: 10 failed auths or claims in 60 s → every request from it gets
`429 {"error": "too many attempts: wait a minute"}` for 60 s. Loopback admin is not limited.

### POST /hub/device/forget  (authenticated)
The calling device revokes itself (the app's "Forget this computer"). 200 `{"ok": true}`.

## C. Sync (authenticated)

### GET /hub/sync
```json
{"hub": 2, "version": "0.4.0", "bridge_id": "b_…", "name": "<host>", "rev": "<16 hex>",
 "addresses": ["https://…"], "default_agent": "main",
 "engine": {"available": true, "version": "AGENT8088-v1.3", "error": ""},
 "agents": [AgentSummary…],
 "catalog": {
   "<agent id>": {
     "active": {"provider": "kindi", "model": "bonsai-2", "permission_mode": "readonly"},
     "providers": [
       {"id": "kindi", "label": "kindi", "configured": true, "has_key": true, "active": true,
        "default_model": "bonsai-2",
        "models": [{"id": "bonsai-2", "available": "yes", "source": "live",
                    "capabilities": {"text": "yes", "tools": "unknown", "image": "unknown", "audio": "unknown"}}],
        "list_state": "live", "list_reason": ""}
     ],
     "commands": [{"name": "help", "description": "…"}],
     "modes": ["readonly", "full-auto"]
   }
 }}
```
- `rev` = first 16 hex of SHA-256 over the canonical JSON of everything except `rev` and
  volatile fields (`busy`, timestamps). Same content → same rev, across restarts.
- `catalog` has an entry for each *running* agent only (a stopped agent is not started just
  to be listed).
- Provider list = engine `GET /api/providers` → `configured`, in the engine's order; label /
  has_key / default_model from `details` when present.
- Models of a provider = union, in this order, de-duplicated:
  1. the engine's `GET /api/models/<provider>` (`source: "engine"`; `list_state` = "live" or
     "stale" from the engine's own `stale` flag, `list_reason` = its `reason`);
  2. a direct read of the provider's own `/models` endpoint by the bridge — only when the
     provider's base URL is known from the engine (`details.base_url` or `/api/config` for the
     active one) **and** the provider needs no key (`api_key_env` empty) or the URL is
     loopback/private-network. No API key is ever read or sent by the bridge. 3 s timeout.
     (`source: "live"`). This is what makes a model added on the model server show up without
     waiting for the engine's one-hour list cache.
  3. the provider's `default_model` and, for the active provider, the active model
     (`source: "configured"`).
  `available`: "yes" when seen in a live listing (engine live or direct), "unknown" when only
  configured or only in a stale list. Capabilities are "unknown" unless the engine reports
  them; `text` is "yes" for a model that is listed.
- `modes`: `["readonly", "full-auto"]` plus `"plan-only"` when that is the current mode.
- Every failure to reach the engine degrades to `engine.available: false` + `error`; the
  endpoint itself still answers 200.

### GET /hub/events?since=<rev>&wait=<seconds ≤ 25>
Long poll. Answers `{"rev": "<current>", "changed": true}` at once when the current rev
differs from `since` (or `since` is missing); otherwise holds the request and answers
`{"rev": "<same>", "changed": false}` after `wait` seconds (default 25), or earlier with
`changed: true` the moment the rev changes. The bridge refreshes its snapshot every 3 s for
status/providers/agents and every 6 s for model lists while at least one client is waiting
or synced in the last 2 minutes; otherwise it idles (no polling of model servers).

`GET /hub/info` gains `"bridge_id"`, `"hub": 2`, and its `addresses` are `https://`.

## D. Local admin (never on the network)

A second listener on `127.0.0.1:<admin_port>` (default mobile port + 1, falls forward to a
free port; plain HTTP, loopback only). Every request must (1) come from a loopback peer,
(2) carry a `Host` of `127.0.0.1:<port>` or `localhost:<port>`, (3) carry the admin key —
`?k=<key>` on GET pages / `X-Admin-Key` on API calls. The admin key is random per bridge
start. `pairing.html` in the bridge home is rewritten at each start as a one-line redirect
to `http://127.0.0.1:<admin_port>/pair?k=<key>` so the familiar "open pairing.html" still
works.

- `GET /pair` — the pairing page (self-contained HTML/JS, QR drawn in the page from a matrix).
- `GET /admin/state` → `{"bridge_id", "name", "version", "port", "fingerprint",
  "interfaces": [{"ip", "label", "kind": "lan|vpn|other", "selected": bool}],
  "pairing": {"payload": {…v3…}, "matrix": [[0/1…]…], "expires_in": 87} | null,
  "devices": [{"id", "name", "created_at", "last_seen", "last_ip"}],
  "engine": {"path": "...", "found": true, "version": "...", "how": "config|env|beside|path|known", "error": ""}}`
  A fresh pairing token is minted when none is live (expired or used).
- `POST /admin/pairing/new` `{"ip": "<optional interface ip>"}` → new token, that interface first.
- `POST /admin/devices/<id>/revoke` → `{"ok": true}`; `POST /admin/devices/revoke-all`.
- `POST /admin/engine` `{"path": "<folder or executable>"}` → validates and remembers the
  Agent8088 location; 400 with a clear reason when it is not an Agent8088 install.

## E. Finding Agent8088 (no hardcoded paths)

Order: (1) `engine_path` in the bridge's own `state.json` (set by the admin page / installer);
(2) env `AGENT8088_BRIDGE_ENGINE` (folder or executable); (3) beside the bridge's own Python;
(4) the bridge's install folder and its parents: `<dir>/.venv|venv/(Scripts|bin)/agent8088[.exe]`;
(5) PATH; (6) the known per-user install locations. No drive scan. A folder is accepted when
one of those executables exists inside it; the result and how it was found are logged and
shown on the pairing page. Paths with spaces and non-ASCII characters are supported.

## F. Logs
Tokens, device keys, pairing tokens and the admin key are never logged; a log line refers to
a device by its `d_…` id. Query strings are stripped of `token=` / `k=` before logging.
