"""Mobile Access: the secure front door for the Agent8088 Mobile app.

The engine's web API binds loopback only, on purpose: it is unauthenticated.
This bridge listens on the network, speaks TLS only (its own pinned
certificate), and for every single request:

  1. answers a non-TLS client with a clear-text 426 and nothing else;
  2. lets `POST /pair/claim` trade a one-time pairing code for a device key;
  3. requires a paired device's key for everything else (401 before a byte
     reaches an engine), and limits repeated failures per address (429);
  4. answers `/hub/...` itself (agents, sync, events - see hub.py, sync.py);
  5. sends `/a/<agent>/<rest>` to that agent's engine as `/<rest>`, and any
     other path to the default agent;
  6. forwards exactly one request per connection (`Connection: close`), so a
     reused connection can never reach the wrong agent's engine.

WebSocket upgrades are spliced both ways untouched. The Host header is
rewritten to the loopback target and any browser Origin header is dropped
(native apps send none; the engine admits origin-less clients by design).

The wire contract is docs/mobile/CONTRACT.md and docs/mobile/CONTRACT-V4-SECURE.md.
"""
from __future__ import annotations

import json
import selectors
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

from . import __version__, env, netinfo
from .security import (CLAIM_REFUSED, INSECURE, RATE_LIMITED, REVOKED, BridgeSecurity)

TOKEN_HEADER = "x-agent8088-token"
_SPLICE_CHUNK = 65536
_BUFFER_HIGH = 1024 * 1024    # stop reading one side while this much waits for the other
_HEAD_LIMIT = 64 * 1024
_HEAD_TIMEOUT = 15.0          # to finish the TLS handshake, and then the request line and headers
_BODY_IDLE_TIMEOUT = 60.0     # silence allowed while a request body is uploading
_RESPONSE_IDLE_TIMEOUT = 900.0  # silence allowed while an engine works on an answer
_SEND_TIMEOUT = 120.0
_FLUSH_TIMEOUT = 10.0         # to deliver what is buffered once one side has closed
_HUB_BODY_LIMIT = 256 * 1024
_REASONS = {200: "OK", 201: "Created", 400: "Bad Request", 401: "Unauthorized",
            403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
            413: "Payload Too Large", 426: "Upgrade Required", 429: "Too Many Requests",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error", 502: "Bad Gateway",
            503: "Service Unavailable", 504: "Gateway Timeout"}


def lan_ip() -> str:
    """Best-effort LAN address (no packets are sent)."""
    return netinfo.primary_ip()


def pairing_urls(port: int) -> list[str]:
    """Every address worth trying from a phone, home/office network first.
    Never a loopback or link-local address."""
    return [f"https://{ip}:{port}" for ip in netinfo.usable_addresses()]


# --------------------------------------------------------------------------
# request parsing
# --------------------------------------------------------------------------

class _Reply(Exception):
    """Stop handling and answer the phone with this status and JSON message."""

    def __init__(self, status: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


class _Request:
    __slots__ = ("method", "target", "version", "headers", "path", "query")

    def __init__(self, method: str, target: str, version: str, headers: list[tuple[str, str, str]]):
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers  # (lower-case name, value, raw line)
        parts = urlsplit(target)
        self.path = parts.path or "/"
        self.query = parts.query

    def header(self, name: str) -> str:
        for key, value, _ in self.headers:
            if key == name:
                return value
        return ""

    def header_values(self, name: str) -> list[str]:
        return [value for key, value, _ in self.headers if key == name]

    @property
    def is_upgrade(self) -> bool:
        connection = ",".join(self.header_values("connection")).lower()
        return "upgrade" in connection and bool(self.header("upgrade"))

    @property
    def chunked(self) -> bool:
        return "chunked" in ",".join(self.header_values("transfer-encoding")).lower()

    @property
    def content_length(self) -> int:
        raw = self.header("content-length")
        if not raw:
            return 0
        try:
            value = int(raw)
        except ValueError:
            raise _Reply(400, "bad Content-Length")
        if value < 0:
            raise _Reply(400, "bad Content-Length")
        return value


def _parse_head(blob: bytes) -> _Request | None:
    lines = blob.decode("latin-1").split("\r\n")
    pieces = lines[0].split(" ")
    if len(pieces) != 3 or not pieces[2].startswith("HTTP/") or not pieces[1].startswith("/"):
        return None
    headers = []
    for raw in lines[1:]:
        if not raw:
            continue
        if ":" not in raw:
            return None
        key, value = raw.split(":", 1)
        headers.append((key.strip().lower(), value.strip(), raw))
    return _Request(pieces[0], pieces[1], pieces[2], headers)


class _BodyTracker:
    """Knows where the current request's body ends inside a byte stream, so the
    bridge forwards exactly one request and nothing that follows it."""

    def __init__(self, request: _Request):
        self._chunked = request.chunked
        self._remaining = 0 if self._chunked else request.content_length
        self.done = (not self._chunked) and self._remaining == 0
        # chunked framing state
        self._state = "size"
        self._line = b""

    def take(self, data: bytes) -> int:
        """How many leading bytes of `data` belong to this request's body."""
        if self.done or not data:
            return 0
        if not self._chunked:
            used = min(len(data), self._remaining)
            self._remaining -= used
            self.done = self._remaining == 0
            return used
        position = 0
        while position < len(data) and not self.done:
            if self._state == "data":
                used = min(len(data) - position, self._remaining)
                position += used
                self._remaining -= used
                if self._remaining == 0:
                    self._state, self._line = "data-end", b""
                continue
            # line-based states: read up to and including the next "\n"
            newline = data.find(b"\n", position)
            if newline < 0:
                self._line += data[position:]
                if len(self._line) > 8192:
                    raise _Reply(400, "bad chunked body")
                position = len(data)
                break
            self._line += data[position:newline + 1]
            position = newline + 1
            line, self._line = self._line.strip(), b""
            if self._state == "size":
                try:
                    self._remaining = int(line.split(b";", 1)[0].strip() or b"x", 16)
                except ValueError:
                    raise _Reply(400, "bad chunked body")
                self._state = "data" if self._remaining else "trailer"
            elif self._state == "data-end":
                if line:
                    raise _Reply(400, "bad chunked body")
                self._state = "size"
            elif self._state == "trailer":
                if not line:
                    self.done = True
        return position


def _dechunk(raw: bytes) -> bytes:
    out, position = b"", 0
    while True:
        newline = raw.find(b"\r\n", position)
        if newline < 0:
            raise _Reply(400, "bad chunked body")
        try:
            size = int(raw[position:newline].split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise _Reply(400, "bad chunked body")
        position = newline + 2
        if size == 0:
            return out
        out += raw[position:position + size]
        position += size + 2


# --------------------------------------------------------------------------
# socket helpers that work for TLS and plain sockets alike
# --------------------------------------------------------------------------

class _Wants:
    """What a non-blocking TLS socket is waiting for at the raw-socket level."""
    __slots__ = ("read_needs_write", "write_needs_read")

    def __init__(self):
        self.read_needs_write = False
        self.write_needs_read = False


def _recv_some(sock: socket.socket, wants: _Wants) -> bytes | None:
    """Data, b"" at end of stream, or None when nothing can be read right now."""
    wants.read_needs_write = False
    try:
        return sock.recv(_SPLICE_CHUNK)
    except ssl.SSLWantReadError:
        return None
    except ssl.SSLWantWriteError:
        wants.read_needs_write = True
        return None
    except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
        return b""
    except (BlockingIOError, InterruptedError):
        return None


def _send_some(sock: socket.socket, data, wants: _Wants) -> int:
    """How many bytes were taken (0 when the socket cannot take any right now)."""
    wants.write_needs_read = False
    try:
        return sock.send(data)
    except ssl.SSLWantWriteError:
        return 0
    except ssl.SSLWantReadError:
        wants.write_needs_read = True
        return 0
    except (BlockingIOError, InterruptedError):
        return 0


# --------------------------------------------------------------------------
# the bridge
# --------------------------------------------------------------------------

class MobileProxy:
    """Authenticates and routes every request from the phone.

    With a `hub`, requests are routed per agent. Without one (embedding
    programs, tests) everything goes to `upstream_port`.
    """

    def __init__(self, upstream_port: int, listen_port: int = 8188, hub=None,
                 listen_host: str = "0.0.0.0", security: BridgeSecurity | None = None, sync=None):
        self.upstream_port = upstream_port
        self.listen_port = listen_port
        self.listen_host = listen_host
        self.security = security or BridgeSecurity(listen_port)
        self.security.port = listen_port
        self.hub = hub
        self.sync = sync
        self._server: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._open: set[socket.socket] = set()
        self._open_lock = threading.Lock()

    # -- lifecycle --

    def _listen(self) -> socket.socket:
        """Bind the listening socket.

        Windows: SO_REUSEADDR would let a second program share the port, so the
        port is taken exclusively. An exclusive bind can be refused for a minute
        or two after a restart while the previous run's phone connections are
        still winding down; a plain bind is tried then, which fails only if
        another program really is listening on the port.
        """
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        modes = ["exclusive", "plain"] if exclusive is not None else ["reuse"]
        failure: OSError | None = None
        for mode in modes:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if mode == "exclusive":
                    server.setsockopt(socket.SOL_SOCKET, exclusive, 1)
                elif mode == "reuse":
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server.bind((self.listen_host, self.listen_port))
                server.listen(64)
                if mode == "plain":
                    env.log("mobile access: the port was not free for exclusive use yet; bound it normally")
                return server
            except OSError as e:
                failure = e
                server.close()
        raise failure if failure is not None else OSError("could not bind the mobile access port")

    def start(self):
        server = self._listen()
        server.settimeout(1.0)  # so stop() is noticed without a new connection
        self._stop.clear()
        self._server = server
        self._accept_thread = threading.Thread(target=self._accept_loop, args=(server,), daemon=True)
        self._accept_thread.start()
        target = "the agent hub" if self.hub is not None else f"127.0.0.1:{self.upstream_port}"
        env.log(f"mobile access (TLS) on {self.listen_host}:{self.listen_port} -> {target}")

    def stop(self):
        self._stop.set()
        server, self._server = self._server, None
        thread, self._accept_thread = self._accept_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self._open_lock:
            open_now = list(self._open)
        for sock in open_now:  # drop phones that are still connected
            self._cut(sock)
        self.security.flush()
        env.log("mobile access stopped")

    @property
    def running(self) -> bool:
        return self._server is not None

    # -- plumbing --

    def _accept_loop(self, server: socket.socket):
        while not self._stop.is_set():
            try:
                client, addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client, addr), daemon=True).start()
        try:
            server.close()
        except OSError:
            pass

    def _track(self, sock: socket.socket) -> None:
        with self._open_lock:
            self._open.add(sock)

    def _untrack(self, sock: socket.socket) -> None:
        with self._open_lock:
            self._open.discard(sock)

    @staticmethod
    def _cut(sock: socket.socket) -> None:
        """Called from another thread: end the TCP connection underneath, and
        leave the socket object (and its TLS state) to the thread that owns it."""
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass

    def _close(self, sock: socket.socket | None, polite: bool = False) -> None:
        """Called by the thread that owns the socket."""
        if sock is None:
            return
        self._untrack(sock)
        if polite and isinstance(sock, ssl.SSLSocket):
            # Say goodbye in TLS, so the phone can tell a complete answer from
            # a connection that was cut.
            try:
                sock.settimeout(1.0)
                sock.unwrap()
            except (OSError, ValueError):
                pass
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _secure(self, raw: socket.socket) -> ssl.SSLSocket | None:
        """TLS-wrap an accepted connection. A client that does not start with a
        TLS hello gets the clear-text 426 and None is returned."""
        raw.settimeout(_HEAD_TIMEOUT)
        try:
            first = raw.recv(1, socket.MSG_PEEK)
        except (socket.timeout, OSError):
            return None
        if not first:
            return None
        if first != b"\x16":
            self._refuse_plain(raw)
            return None
        try:
            secured = self.security.context.wrap_socket(raw, server_side=True,
                                                        do_handshake_on_connect=False)
        except (OSError, ValueError):
            return None
        # From here on the TLS socket is the one to track and close.
        with self._open_lock:
            self._open.discard(raw)
            self._open.add(secured)
        try:
            secured.settimeout(_HEAD_TIMEOUT)
            secured.do_handshake()
        except (OSError, ValueError):  # ssl.SSLError and timeouts are OSErrors
            self._close(secured)
            return None
        return secured

    def _refuse_plain(self, raw: socket.socket) -> None:
        """An old app talking plain HTTP: tell it why, in clear, and process nothing."""
        try:
            # Take in the request head first (briefly), so closing does not
            # reset the connection before the answer is read.
            raw.settimeout(2.0)
            seen = b""
            while b"\r\n\r\n" not in seen and len(seen) < _HEAD_LIMIT:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                seen += chunk
        except OSError:
            pass
        self._respond(raw, 426, {"error": INSECURE, "hub": 2})
        try:
            raw.shutdown(socket.SHUT_WR)
            raw.settimeout(1.0)
            while raw.recv(4096):
                pass
        except OSError:
            pass

    def _handle(self, raw: socket.socket, addr):
        self._track(raw)
        client: socket.socket | None = None
        upstream: socket.socket | None = None
        ip = str(addr[0])
        try:
            client = self._secure(raw)
            if client is None:
                return
            head = self._read_head(client)
            if head is None:
                return
            blob, rest = head
            request = _parse_head(blob)
            if request is None:
                raise _Reply(400, "bad request")
            if self.security.limiter.blocked(ip):
                raise _Reply(429, RATE_LIMITED)
            path = request.path
            if path == "/pair/claim":
                self._claim(client, request, rest, ip)
                return
            device, used_key = self._authenticate(request, ip)
            query = urlencode([(k, v) for k, v in parse_qsl(request.query, keep_blank_values=True)
                               if k != "token"])

            if path == "/hub" or path.startswith("/hub/"):
                body = self._read_body(client, request, rest)
                status, payload = self._hub(request.method.upper(), path, query, body, device)
                self._respond(client, status, payload)
                return

            port, upstream_path = self._route(path)
            target = upstream_path + (f"?{query}" if query else "")
            try:
                upstream = socket.create_connection(("127.0.0.1", port), timeout=10)
            except OSError as e:
                raise _Reply(502, f"the agent's engine is not reachable: {e}")
            self._track(upstream)
            self._forward(client, upstream, request, target, port, rest, used_key)
        except _Reply as reply:
            if client is not None:
                self._respond(client, reply.status, {"error": reply.message, **reply.extra})
        except Exception as e:  # noqa: BLE001
            env.log(env.scrub(f"mobile: connection error: {type(e).__name__}: {e}"))
        finally:
            self._close(upstream)
            if client is not None:
                self._close(client, polite=True)
            else:
                self._close(raw)

    # -- pairing and auth --

    def _claim(self, client: socket.socket, request: _Request, rest: bytes, ip: str) -> None:
        if request.method.upper() != "POST":
            raise _Reply(405, "use POST here")
        raw = self._read_body(client, request, rest)
        try:
            body = json.loads(raw.decode("utf-8")) if raw.strip() else None
        except (ValueError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict):
            raise _Reply(400, "expected a JSON object with pairing_token")
        token = body.get("pairing_token")
        name = body.get("device_name")
        client_id = body.get("device_id")
        if not isinstance(token, str) or not token or len(token) > 256:
            raise _Reply(400, "pairing_token is required")
        if name is not None and not isinstance(name, str):
            raise _Reply(400, "device_name must be text")
        if client_id is not None and not isinstance(client_id, str):
            raise _Reply(400, "device_id must be text")
        result = self.security.claim(token, name, client_id or "", ip)
        if result is None:
            self.security.limiter.failure(ip)
            env.log(f"mobile: refused a pairing attempt from {ip}")
            raise _Reply(403, CLAIM_REFUSED)
        result["version"] = __version__
        if self.sync is not None:
            self.sync.poke()
        self._respond(client, 200, result)

    def _authenticate(self, request: _Request, ip: str) -> tuple[dict, str]:
        """(device, the key it used), or the 401 the contract asks for."""
        candidates = list(request.header_values(TOKEN_HEADER))
        for value in request.header_values("authorization"):
            if value.lower().startswith("bearer "):
                candidates.append(value[7:].strip())
        # key as a query parameter (WebSocket clients that cannot set headers)
        candidates += [value for key, value in parse_qsl(request.query, keep_blank_values=True)
                       if key == "token"]
        candidates = [c for c in candidates if c]
        found, used = None, ""
        for candidate in candidates:
            device = self.security.authenticate(candidate)
            if device is not None and found is None:
                found, used = device, candidate
        if found is None:
            self.security.limiter.failure(ip)
            if not candidates:
                env.log(f"mobile: rejected a request without a device key from {ip}")
                raise _Reply(401, "pairing token required")
            env.log(f"mobile: rejected an unknown device key from {ip}")
            raise _Reply(401, REVOKED, {"code": "revoked"})
        self.security.touch(found["id"], ip)
        return found, used

    def _hub(self, method: str, path: str, query: str, body: bytes, device: dict) -> tuple[int, object]:
        """Answer one /hub/... request."""
        if path == "/hub/device/forget":
            if method != "POST":
                return 405, {"error": "use POST here"}
            self.security.revoke(device["id"])
            return 200, {"ok": True}
        if self.hub is None:
            return 404, {"error": "this bridge has no agent hub"}
        if path in ("/hub/sync", "/hub/events"):
            if self.sync is None:
                return 404, {"error": "sync is not available"}
            if method != "GET":
                return 405, {"error": "use GET here"}
            try:
                if path == "/hub/sync":
                    return 200, self.sync.snapshot()
                params = parse_qs(query or "", keep_blank_values=True)
                since = (params.get("since") or [""])[-1]
                try:
                    wait = float((params.get("wait") or ["25"])[-1] or 25)
                except ValueError:
                    return 400, {"error": "wait must be a number of seconds"}
                if wait != wait or wait < 0:
                    return 400, {"error": "wait must be a number of seconds"}
                return 200, self.sync.wait(since, wait)
            except Exception as e:  # noqa: BLE001
                env.log(f"sync: {path} failed: {type(e).__name__}: {e}")
                return 500, {"error": f"the hub hit an unexpected problem: {e}"}
        status, payload = self.hub.handle(method, path, query, body, self.listen_port)
        if method != "GET" and self.sync is not None:
            self.sync.poke()
        return status, payload

    # -- reading the request --

    def _read_head(self, client: socket.socket) -> tuple[bytes, bytes] | None:
        """(header block, bytes already read past it), or None if the phone went away."""
        deadline = time.monotonic() + _HEAD_TIMEOUT
        head = b""
        while b"\r\n\r\n" not in head:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None  # too slow: a half-open or idle connection
            client.settimeout(remaining)
            try:
                chunk = client.recv(_SPLICE_CHUNK)
            except (socket.timeout, OSError):
                return None
            if not chunk:
                return None
            head += chunk
            if len(head) > _HEAD_LIMIT and b"\r\n\r\n" not in head[:_HEAD_LIMIT + 4]:
                raise _Reply(431, "request headers too large")
        blob, rest = head.split(b"\r\n\r\n", 1)
        return blob, rest

    def _read_body(self, client: socket.socket, request: _Request, rest: bytes) -> bytes:
        """The whole body of a request the bridge answers itself."""
        tracker = _BodyTracker(request)
        if not request.chunked and request.content_length > _HUB_BODY_LIMIT:
            raise _Reply(413, "request body too large")
        raw = rest[:tracker.take(rest)]
        client.settimeout(_HEAD_TIMEOUT)
        while not tracker.done:
            try:
                chunk = client.recv(_SPLICE_CHUNK)
            except (socket.timeout, OSError):
                raise _Reply(400, "the request body did not arrive")
            if not chunk:
                raise _Reply(400, "the request body did not arrive")
            raw += chunk[:tracker.take(chunk)]
            if len(raw) > _HUB_BODY_LIMIT * 2:
                raise _Reply(413, "request body too large")
        return _dechunk(raw) if request.chunked else raw

    def _route(self, path: str) -> tuple[int, str]:
        """(engine port, path as the engine should see it)."""
        if path == "/a" or path.startswith("/a/"):
            agent_id, _, tail = path[3:].partition("/")
            if self.hub is None:
                raise _Reply(404, "this bridge has no agent hub")
            return self._agent_port(agent_id), "/" + tail
        if self.hub is None:
            return self.upstream_port, path
        return self._agent_port(None), path

    def _agent_port(self, agent_id: str | None) -> int:
        from .hub import HubError
        try:
            return self.hub.upstream_port(agent_id)
        except HubError as e:
            raise _Reply(e.status, e.message)

    # -- forwarding --

    def _forward(self, client: socket.socket, upstream: socket.socket, request: _Request,
                 target: str, port: int, rest: bytes, used_key: str) -> None:
        upgrade = request.is_upgrade
        out = [f"{request.method} {target} {request.version}", f"Host: 127.0.0.1:{port}"]
        for key, value, raw in request.headers:
            if key in ("host", "origin", TOKEN_HEADER):
                continue  # rewrite host; drop browser origin + our key
            if key == "authorization" and value.lower().startswith("bearer ") \
                    and value[7:].strip() == used_key:
                continue  # the device key is ours, not the engine's
            if not upgrade and key in ("connection", "keep-alive", "proxy-connection"):
                continue
            out.append(raw)
        if not upgrade:
            out.append("Connection: close")
        head = ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")

        if upgrade:
            self._keepalive(client)
            self._pump(client, upstream, None, head + rest)
            return
        tracker = _BodyTracker(request)
        first = rest[:tracker.take(rest)]
        self._pump(client, upstream, tracker, head + first)

    def _pump(self, client: socket.socket, upstream: socket.socket,
              tracker: _BodyTracker | None, first: bytes) -> None:
        """Move bytes between the phone and the engine from this one thread.

        With a `tracker` (an ordinary request): the rest of this request's
        body goes up and the response comes down until the engine closes;
        anything the phone sends after this one request is dropped, never
        forwarded. Without one (a WebSocket): both directions are spliced
        until either side closes.

        Both sockets are non-blocking and only this thread touches them, which
        is what a TLS connection needs: a TLS read can need the socket to be
        writable and the other way round, and decrypted bytes can be waiting
        inside the TLS layer when the socket itself has nothing to read - so
        every round tries to read before it waits.
        """
        websocket = tracker is None
        to_client = bytearray()
        to_upstream = bytearray(first)
        client_wants, upstream_wants = _Wants(), _Wants()
        client_eof = upstream_eof = False
        closing_since: float | None = None
        last = time.monotonic()
        selector = selectors.DefaultSelector()
        registered: dict[socket.socket, int] = {}

        def watch(sock: socket.socket, mask: int) -> None:
            if registered.get(sock, 0) == mask:
                return
            if sock in registered:
                if mask:
                    selector.modify(sock, mask)
                else:
                    selector.unregister(sock)
            elif mask:
                selector.register(sock, mask)
            if mask:
                registered[sock] = mask
            else:
                registered.pop(sock, None)

        try:
            client.setblocking(False)
            upstream.setblocking(False)
            while True:
                moved = False
                if to_client:
                    sent = _send_some(client, bytes(to_client[:_SPLICE_CHUNK]), client_wants)
                    if sent:
                        del to_client[:sent]
                        moved = True
                if to_upstream:
                    sent = _send_some(upstream, bytes(to_upstream[:_SPLICE_CHUNK]), upstream_wants)
                    if sent:
                        del to_upstream[:sent]
                        moved = True

                if upstream_eof and not to_client:
                    return  # the engine finished and the phone has all of it
                if client_eof and websocket and not to_upstream:
                    return  # the phone closed its WebSocket
                if client_eof and not websocket and not tracker.done:
                    return  # the phone left in the middle of its upload

                if not upstream_eof and len(to_client) < _BUFFER_HIGH:
                    data = _recv_some(upstream, upstream_wants)
                    if data:
                        to_client += data
                        moved = True
                    elif data is not None:
                        upstream_eof = True
                        closing_since = closing_since or time.monotonic()
                        moved = True
                if not client_eof and len(to_upstream) < _BUFFER_HIGH:
                    data = _recv_some(client, client_wants)
                    if data:
                        if websocket:
                            to_upstream += data
                        else:
                            used = tracker.take(data)
                            if used:
                                to_upstream += data[:used]
                        moved = True
                    elif data is not None:
                        client_eof = True
                        if websocket:
                            closing_since = closing_since or time.monotonic()
                        moved = True
                if moved:
                    last = time.monotonic()
                    continue

                client_mask = upstream_mask = 0
                if not client_eof and len(to_upstream) < _BUFFER_HIGH:
                    client_mask |= (selectors.EVENT_WRITE if client_wants.read_needs_write
                                    else selectors.EVENT_READ)
                if to_client:
                    client_mask |= (selectors.EVENT_READ if client_wants.write_needs_read
                                    else selectors.EVENT_WRITE)
                if not upstream_eof and len(to_client) < _BUFFER_HIGH:
                    upstream_mask |= selectors.EVENT_READ
                if to_upstream:
                    upstream_mask |= selectors.EVENT_WRITE
                watch(client, client_mask)
                watch(upstream, upstream_mask)
                if not registered:
                    return
                events = selector.select(timeout=1.0)
                if self._stop.is_set():
                    return
                if events:
                    continue
                now = time.monotonic()
                if closing_since is not None and now - closing_since > _FLUSH_TIMEOUT:
                    return  # one side is gone and the other does not take the rest
                if not websocket:
                    limit = _RESPONSE_IDLE_TIMEOUT if tracker.done else _BODY_IDLE_TIMEOUT
                    if now - last > limit:
                        return
        except (OSError, ValueError):  # includes ssl.SSLError and a socket cut by stop()
            return
        finally:
            selector.close()

    @staticmethod
    def _keepalive(sock: socket.socket) -> None:
        """Notice a phone that vanished without closing its WebSocket."""
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows: (on, idle ms, interval ms)
                sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 60_000, 15_000))
            else:
                for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPALIVE", 60),
                                    ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
                    option = getattr(socket, name, None)
                    if option is not None:
                        try:
                            sock.setsockopt(socket.IPPROTO_TCP, option, value)
                        except OSError:
                            pass
        except (OSError, AttributeError, ValueError):
            pass

    def _respond(self, client: socket.socket, status: int, payload) -> None:
        try:
            body = json.dumps(payload).encode("utf-8")
            reason = _REASONS.get(status, "Error" if status >= 400 else "OK")
            client.settimeout(_HEAD_TIMEOUT)
            client.sendall(
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                f"Connection: close\r\n\r\n".encode("latin-1") + body)
        except (OSError, ValueError):
            pass
