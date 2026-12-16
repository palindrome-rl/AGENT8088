# Agent8088 web API changelog

The engine's web interface (`agent8088 --web`) is used by the bundled web UI and
by other clients, such as the mobile app through the mobile bridge. This file
lists what each API version promises and every addition to it.

## Rules for API v1

- Within v1, fields, messages and endpoints are only **added**. Nothing a client
  may rely on is removed or renamed. Such a change would be API v2.
- Clients ignore fields and message types they do not know.
- Each addition gets a feature name in `GET /api/version` (`features`), so a
  client can turn a feature on only when the engine it talks to has it.
- `tests/fixtures/mobile_api_v1/contract.json` lists the endpoints, reply fields
  and socket message fields clients depend on.
  `tests/test_mobile_api_contract.py` fails when one of them goes. To change the
  contract, edit that file in the same PR and add an entry here.

## Finding the version

- `GET /api/version` returns `{"version": 1, "engine_version": "1.4.0", "features": [...]}`.
- `GET /api/status` carries the same object as `api`.
- The socket's `hello` reply carries it as `api`.

An engine without `/api/version` predates this changelog: treat it as v1 with
`client_id` and `session_updated` only (production 1.4.0).

## Additions

| Feature | What it adds |
| --- | --- |
| `client_id` | A client names itself with the `X-Agent8088-Client` header, a `client_id` query parameter, or `{"type":"hello","client_id":…}` on the socket. Each named client has its own open chat. A new id starts in a blank chat. Ids are 8 to 64 characters of letters, digits, `_` and `-`. |
| `session_updated` | Socket message `{"type":"session_updated","session_id":…}`, sent to the other named clients viewing a chat when a turn in it finishes. |
| `verdict` | The `answer` message carries `verdict`: `{"level", "reason", "assurance"}`. `level` is `verified`, `partly_verified`, `not_verified`, `could_not_verify`, or empty when nothing was changed. `assurance` is `tested`, `exercised`, `inspected`, `unchecked`, `failed`, or empty. The notes at the end of `text` are unchanged. |
| `sessions_updated_at` | Each `GET /api/sessions` item carries `updated_at`, in seconds since 1970 (UTC), next to the local-time `updated` string. |
| `turn_resume` | A named client that sends `{"type":"hello","resume":true}` keeps its chat turns running when its socket closes. Every frame of such a turn carries `seq`, a number counted per client that only goes up. On its next socket the client sends `{"type":"hello","resume":true,"after_seq":N}` with the highest `seq` it saw. The `hello` reply carries `resume`: `{"seq", "held", "running", "session_id"}`, then the frames after `N` follow, then the rest of the turn as it happens. Approval and plan prompts of the turn wait for the next socket (for their usual time) and can be answered there, and `interrupt` from it stops the turn. `held` is false when some frames after `N` are no longer held: reload the chat. The client's latest turn is held until 10 minutes after it ends. Without `resume`, a closed socket still stops its turn. |
