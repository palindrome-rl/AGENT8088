# Mobile access

`agent8088 --mobile` lets the Agent8088 mobile app use this computer's agent. It
starts the engine and a bridge the phone connects to. The phone never reaches
the engine directly.

## Set up

1. In the folder the agent should work in, run:

   ```
   agent8088 --mobile
   ```

   The pairing page opens in the browser. Its link is also printed.

2. In the app, scan the code on the pairing page. The code works once and
   for two minutes. Each phone gets its own key, which can be revoked on the
   pairing page.

`agent8088 --mobile-stop` stops a running bridge. So does Ctrl+C in its window.

| Option | What it does |
| --- | --- |
| `--mobile-port PORT` | Port phones connect to (default 8188). Open it in the firewall for the local network or Tailscale. |
| `--mobile-interface IP` | Network address the pairing code offers first. Remembered. |
| `--mobile-home DIR` | Folder for the bridge's state (also `AGENT8088_MOBILE_HOME`). |

## How it works

- **Engine.** The default agent is an ordinary `agent8088 --web` process started
  in the current folder, with the usual config and data folder. It listens on
  loopback only.
- **Bridge.** Serves the phone over TLS on the mobile port with a self-signed
  EC P-256 certificate. The pairing code carries its fingerprint, and the app
  accepts no other certificate. Requests need the device key in
  `X-Agent8088-Token`. Paths under `/a/<agent>/` are passed to that agent's
  engine, with the device key removed.
- **Hub.** Further agents made from the phone each run as their own engine,
  with their own config copy, persona and data folder, started when first
  used.
- **Pairing page.** On `127.0.0.1` only, behind a key in its URL: shows the
  code, the paired phones and the network addresses.

The wire contracts are [CONTRACT.md](CONTRACT.md) (hub, agents) and
[CONTRACT-V4-SECURE.md](CONTRACT-V4-SECURE.md) (pairing, device keys, sync).
What the engine's own interface promises is in
[../api/CHANGELOG.md](../api/CHANGELOG.md).

## Where its state lives

In this order:

1. `--mobile-home` or `AGENT8088_MOBILE_HOME`
2. the standalone desktop bridge's folder (`AGENT8088_DESKTOP_HOME`, else
   `~/.agent8088-desktop`) when it holds a bridge certificate, so phones
   paired with that bridge keep working without pairing again
3. `mobile/` in the engine's data folder

The folder holds the certificate and its key, the paired devices (only a hash
of each key), `agents.json` and each extra agent's folder, and `mobile.log`.

## Ownership

The bridge was built by the Agent8088 mobile team and handed over to the
Agent8088 team, who maintain it here. Changes to what the phone sees (the
wire contracts above and API v1) are reviewed by the mobile team. New needs on
the phone side are requested as issues in this repository.
