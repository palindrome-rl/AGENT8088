"""The mobile bridge (agent8088.mobile): pairing, device keys, and forwarding to
the engine, driven over a real TLS socket the way the phone does it.

A fake engine on loopback records what reaches it, so the tests can check that
the device key never does and that the app's own headers (X-Agent8088-Client)
do.
"""
import hashlib
import http.server
import json
import socket
import ssl
import threading

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("qrcode")

from agent8088.mobile import env  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Engine(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.seen = []
        engine = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                engine.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                body = json.dumps({"model": "fake", "session_id": ""}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(env, "DESKTOP_HOME", tmp_path)
    monkeypatch.setattr(env, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(env, "LOG_FILE", tmp_path / "mobile.log")
    from agent8088.mobile.proxy import MobileProxy
    from agent8088.mobile.security import BridgeSecurity

    engine = _Engine()
    threading.Thread(target=engine.serve_forever, daemon=True).start()
    port = _free_port()
    security = BridgeSecurity(port, home=tmp_path)
    proxy = MobileProxy(engine.server_address[1], listen_port=port, hub=None,
                        listen_host="127.0.0.1", security=security, sync=None)
    proxy.start()
    yield proxy, security, engine
    proxy.stop()
    engine.shutdown()


def _tls(port: int, fingerprint: str) -> ssl.SSLSocket:
    """Connect as the app does: any certificate is accepted at the TLS layer,
    then its SHA-256 must equal the fingerprint from the pairing code."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    sock = context.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=10))
    seen = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
    assert seen == fingerprint
    return sock


def _request(port, fingerprint, method, path, body=None, headers=None):
    sock = _tls(port, fingerprint)
    data = json.dumps(body).encode() if body is not None else b""
    lines = [f"{method} {path} HTTP/1.1", "Host: phone", "Connection: close"]
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    if body is not None:
        lines += ["Content-Type: application/json", f"Content-Length: {len(data)}"]
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + data)
    reply = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        reply += chunk
    sock.close()
    head, _, payload = reply.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(payload.decode() or "null")


def _pair(proxy, security):
    code = security.new_pairing()["payload"]
    assert code["v"] == 3 and code["fp"] == security.fingerprint
    status, reply = _request(proxy.listen_port, security.fingerprint, "POST", "/pair/claim",
                             {"pairing_token": code["pt"], "device_name": "test phone", "device_id": "dev-1"})
    assert status == 200, reply
    return reply["device_key"], code


def test_a_phone_pairs_once_and_its_key_works(bridge):
    proxy, security, engine = bridge
    key, code = _pair(proxy, security)
    status, reply = _request(proxy.listen_port, security.fingerprint, "GET", "/api/status",
                             headers={"X-Agent8088-Token": key, "X-Agent8088-Client": "phone-0001"})
    assert status == 200 and reply["model"] == "fake"
    path, headers = engine.seen[-1]
    assert path == "/api/status"
    # The app's client id reaches the engine; the device key does not.
    assert headers.get("x-agent8088-client") == "phone-0001"
    assert "x-agent8088-token" not in headers
    # The pairing code works only once.
    status, _ = _request(proxy.listen_port, security.fingerprint, "POST", "/pair/claim",
                         {"pairing_token": code["pt"], "device_name": "second"})
    assert status == 403


def test_the_key_in_a_query_is_not_passed_on(bridge):
    proxy, security, engine = bridge
    key, _ = _pair(proxy, security)
    status, _ = _request(proxy.listen_port, security.fingerprint, "GET", f"/api/status?token={key}&x=1")
    assert status == 200
    assert engine.seen[-1][0] == "/api/status?x=1"


def test_requests_without_a_valid_key_are_refused(bridge):
    proxy, security, engine = bridge
    _pair(proxy, security)
    assert _request(proxy.listen_port, security.fingerprint, "GET", "/api/status")[0] == 401
    status, reply = _request(proxy.listen_port, security.fingerprint, "GET", "/api/status",
                             headers={"X-Agent8088-Token": "not-a-key"})
    assert status == 401 and reply.get("code") == "revoked"
    assert engine.seen == []


def test_a_revoked_phone_is_refused(bridge):
    proxy, security, engine = bridge
    key, _ = _pair(proxy, security)
    assert _request(proxy.listen_port, security.fingerprint, "POST", "/hub/device/forget", {},
                    headers={"X-Agent8088-Token": key})[0] == 200
    assert _request(proxy.listen_port, security.fingerprint, "GET", "/api/status",
                    headers={"X-Agent8088-Token": key})[0] == 401


def test_plain_http_is_refused(bridge):
    proxy, _, engine = bridge
    with socket.create_connection(("127.0.0.1", proxy.listen_port), timeout=10) as sock:
        sock.sendall(b"GET /api/status HTTP/1.1\r\nHost: x\r\n\r\n")
        reply = sock.recv(65536)
    assert b" 426 " in reply.split(b"\r\n", 1)[0]
    assert engine.seen == []


def test_device_keys_are_stored_only_as_hashes(bridge, tmp_path):
    proxy, security, _ = bridge
    key, _ = _pair(proxy, security)
    stored = (tmp_path / "state.json").read_text(encoding="utf-8")
    assert key not in stored


def test_mobile_home_prefers_an_existing_standalone_bridge(tmp_path, monkeypatch):
    standalone = tmp_path / "desktop"
    standalone.mkdir()
    monkeypatch.delenv("AGENT8088_MOBILE_HOME", raising=False)
    monkeypatch.setenv("AGENT8088_DESKTOP_HOME", str(standalone))
    monkeypatch.setenv("AGENT8088_HOME", str(tmp_path / "engine"))
    assert env._choose_home() == tmp_path / "engine" / "mobile"
    (standalone / env.CERT_FILE).write_text("cert", encoding="utf-8")
    assert env._choose_home() == standalone
    monkeypatch.setenv("AGENT8088_MOBILE_HOME", str(tmp_path / "chosen"))
    assert env._choose_home() == tmp_path / "chosen"
