"""Who may talk to the bridge: its certificate, one-time pairing, device keys.

    bridge-cert.pem / bridge-key.pem   self-signed EC P-256 certificate (pinned by the phone)
    state.json  "bridge_id"            random id of this bridge install
    state.json  "devices"              paired phones: id, name, SHA-256 of the key, last seen

A device key is shown exactly once (in the answer to /pair/claim); only its
SHA-256 is kept. The pairing token lives in memory only, for two minutes, and
works once. Nothing in this module logs a key or a token: log lines name a
device by its `d_...` id.

The wire contract is docs/mobile/CONTRACT-V4-SECURE.md.
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import hmac
import json
import math
import os
import secrets
import socket
import ssl
import threading
import time
from pathlib import Path

from . import env, netinfo

CERT_NAME = "bridge-cert.pem"
KEY_NAME = "bridge-key.pem"
PAIR_TTL_ENV = "AGENT8088_BRIDGE_PAIR_TTL"        # seconds a pairing code lives (default 120)
RATE_WINDOW_ENV = "AGENT8088_BRIDGE_RATE_WINDOW"  # seconds (default 60)
RATE_MAX_ENV = "AGENT8088_BRIDGE_RATE_MAX"        # failures inside the window (default 10)
MAX_WRONG_CLAIMS = 5
MAX_DEVICE_NAME = 60
MAX_DEVICES = 64
LAST_SEEN_WRITE_SECONDS = 60.0
CLAIM_REFUSED = ("this pairing code has expired or was already used: open the pairing page "
                 "on the computer for a fresh one")
REVOKED = "this phone is no longer paired with this computer: scan the pairing code again"
RATE_LIMITED = "too many attempts: wait a minute"
INSECURE = ("this computer now requires the secure connection: update Agent8088 Mobile "
            "and scan the pairing code again")


def _env_number(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return min(max(value, low), high)


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()


def clean_device_name(value) -> str:
    """Trimmed, control characters removed, at most 60 characters; never empty."""
    if not isinstance(value, str):
        return "iPhone"
    name = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127
                   and not 0x80 <= ord(ch) < 0xA0 and ch not in "  ")
    name = " ".join(name.split())[:MAX_DEVICE_NAME].strip()
    return name or "iPhone"


def host_name() -> str:
    try:
        return socket.gethostname() or "computer"
    except OSError:
        return "computer"


# --------------------------------------------------------------------------
# certificate
# --------------------------------------------------------------------------

def _make_certificate(cert_path: Path, key_path: Path) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    host = host_name()
    try:
        dns_name = host.encode("idna").decode("ascii")
        if not dns_name or len(dns_name) > 253:
            raise ValueError
    except (UnicodeError, ValueError):
        dns_name = "agent8088-bridge"
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, (host[:60] or "agent8088-bridge")),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Agent8088 mobile bridge")])
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        san = x509.SubjectAlternativeName([x509.DNSName(dns_name)])
    except ValueError:
        san = x509.SubjectAlternativeName([x509.DNSName("agent8088-bridge")])
    certificate = (x509.CertificateBuilder()
                   .subject_name(subject).issuer_name(subject)
                   .public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=3650))
                   .add_extension(san, critical=False)
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode("ascii")
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    # Key first: a certificate without its key would be reused as "existing".
    env.write_text_atomic(key_path, key_pem, private=True)
    env.write_text_atomic(cert_path, cert_pem)


def _fingerprint_of(cert_path: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii"))
    return hashlib.sha256(der).hexdigest()


def load_certificate(home: Path) -> tuple[ssl.SSLContext, str]:
    """(server TLS context, SHA-256 fingerprint of the certificate). The pair is
    created on first use and then kept: phones pin the fingerprint."""
    cert_path, key_path = Path(home) / CERT_NAME, Path(home) / KEY_NAME

    def build() -> tuple[ssl.SSLContext, str]:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cert_path), str(key_path))
        try:
            context.set_alpn_protocols(["http/1.1"])
        except (NotImplementedError, ssl.SSLError):
            pass
        # A phone that closes its sending side without a TLS goodbye still gets
        # its answer.
        context.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
        return context, _fingerprint_of(cert_path)

    if cert_path.is_file() and key_path.is_file():
        try:
            if os.name != "nt":
                env.protect_private_file(key_path)  # keep the key file user-only
            return build()
        except (OSError, ValueError, ssl.SSLError) as e:
            env.log(f"bridge: the saved certificate could not be used ({type(e).__name__}); "
                    "making a new one - phones have to be paired again")
    _make_certificate(cert_path, key_path)
    made = build()
    env.log(f"bridge: created a new certificate (fingerprint {made[1][:16]}...)")
    return made


def short_fingerprint(fingerprint: str) -> str:
    """First 16 hex digits in groups of four, for people to compare."""
    head = fingerprint[:16].upper()
    return " ".join(head[i:i + 4] for i in range(0, len(head), 4))


# --------------------------------------------------------------------------
# rate limit
# --------------------------------------------------------------------------

class RateLimiter:
    """Per remote address: `limit` failures inside `window` seconds block every
    request from that address for `window` seconds."""

    def __init__(self, limit: int, window: float):
        self.limit = max(1, int(limit))
        self.window = float(window)
        self._lock = threading.Lock()
        self._failures: dict[str, collections.deque] = {}
        self._blocked: dict[str, float] = {}

    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            until = self._blocked.get(ip)
            if until is None:
                return False
            if now < until:
                return True
            del self._blocked[ip]
            return False

    def failure(self, ip: str) -> bool:
        """Count one failed auth or claim; True when the address is now blocked."""
        now = time.monotonic()
        with self._lock:
            if len(self._failures) > 4096:  # an address sweep must not grow this without bound
                self._failures = {k: v for k, v in self._failures.items()
                                  if v and now - v[-1] < self.window}
            recent = self._failures.setdefault(ip, collections.deque())
            recent.append(now)
            while recent and now - recent[0] > self.window:
                recent.popleft()
            if len(recent) >= self.limit:
                self._blocked[ip] = now + self.window
                del self._failures[ip]
                return True
            return False


# --------------------------------------------------------------------------
# the security state of one bridge
# --------------------------------------------------------------------------

class BridgeSecurity:
    """Thread-safe. One per running bridge."""

    def __init__(self, port: int = 8188, home: Path | None = None):
        self.port = port
        self.home = Path(home) if home else env.DESKTOP_HOME
        self.home.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.pair_ttl = _env_number(PAIR_TTL_ENV, 120.0, 0.2, 3600.0)
        self.limiter = RateLimiter(int(_env_number(RATE_MAX_ENV, 10, 1, 100000)),
                                   _env_number(RATE_WINDOW_ENV, 60.0, 0.2, 3600.0))
        self.context, self.fingerprint = load_certificate(self.home)
        self.name = host_name()
        state = env.load_state()
        bridge_id = state.get("bridge_id")
        if not (isinstance(bridge_id, str) and bridge_id.startswith("b_") and len(bridge_id) == 18):
            bridge_id = "b_" + secrets.token_hex(8)
            env.save_state({"bridge_id": bridge_id})
        self.bridge_id = bridge_id
        if "mobile_token" in state:
            # The shared token of 0.3 is not accepted any more; do not keep it around.
            env.save_state({"mobile_token": None})
            env.log("bridge: the old shared pairing token was removed; phones pair with the code now")
        self._devices: dict[str, dict] = {}
        for record in state.get("devices") or []:
            if (isinstance(record, dict) and isinstance(record.get("id"), str)
                    and isinstance(record.get("key_sha256"), str) and len(record["key_sha256"]) == 64):
                self._devices[record["id"]] = dict(record)
        selected = state.get("preferred_interface")
        self._selected_ip = selected if isinstance(selected, str) else ""
        self._dirty_seen = False
        self._last_seen_write = 0.0
        # pairing token (memory only)
        self._pair_token: str | None = None
        self._pair_expires = 0.0      # time.time()
        self._pair_wrong = 0
        self._pair_ip = ""
        self._last_paired: dict | None = None  # {"name", "id", "at"} of the newest claim

    # ------------------------------------------------------------ addresses

    def addresses(self) -> list[str]:
        with self._lock:
            selected = self._selected_ip
        return [f"https://{ip}:{self.port}" for ip in netinfo.ordered_addresses(selected)]

    def interfaces(self) -> list[dict]:
        with self._lock:
            selected = self._pair_ip or self._selected_ip
        return netinfo.interfaces(selected)

    # ------------------------------------------------------------ devices

    def _public(self, record: dict) -> dict:
        return {"id": record["id"], "name": record.get("name") or "iPhone",
                "created_at": float(record.get("created_at") or 0.0),
                "last_seen": float(record.get("last_seen") or 0.0),
                "last_ip": str(record.get("last_ip") or "")}

    def _write_devices(self) -> None:
        with self._lock:
            records = [dict(r) for r in self._devices.values()]
            self._dirty_seen = False
            self._last_seen_write = time.monotonic()
        env.change_state(lambda state: state.__setitem__("devices", records))

    def devices(self) -> list[dict]:
        with self._lock:
            return [self._public(r) for r in self._devices.values()]

    def register_device(self, name: str, client_id: str = "", ip: str = "",
                        key: str | None = None) -> tuple[dict, str]:
        """Add a paired device and return (its public record, its key). The key
        is not kept. `key` lets an embedding program or a test choose it."""
        key = key or secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            if client_id:  # the same phone pairing again replaces its old entry
                for old_id in [d for d, r in self._devices.items() if r.get("client_id") == client_id]:
                    del self._devices[old_id]
            while len(self._devices) >= MAX_DEVICES:  # drop the one unused for longest
                oldest = min(self._devices.values(),
                             key=lambda r: float(r.get("last_seen") or r.get("created_at") or 0))
                del self._devices[oldest["id"]]
            device_id = "d_" + secrets.token_hex(6)
            while device_id in self._devices:
                device_id = "d_" + secrets.token_hex(6)
            record = {"id": device_id, "name": clean_device_name(name), "key_sha256": key_hash(key),
                      "created_at": now, "last_seen": now, "last_ip": ip, "client_id": client_id}
            self._devices[device_id] = record
            public = self._public(record)
        self._write_devices()
        return public, key

    def authenticate(self, key: str) -> dict | None:
        """The device this key belongs to (public record), or None. Every
        stored hash is compared, in constant time each."""
        if not isinstance(key, str) or not key or len(key) > 512:
            return None
        presented = key_hash(key).encode("ascii")
        found = None
        with self._lock:
            for record in self._devices.values():
                if hmac.compare_digest(record["key_sha256"].encode("ascii"), presented):
                    found = record
            return self._public(found) if found is not None else None

    def touch(self, device_id: str, ip: str) -> None:
        """Remember when and from where a device was last seen (state.json is
        written at most once a minute for this)."""
        write = False
        with self._lock:
            record = self._devices.get(device_id)
            if record is None:
                return
            record["last_seen"] = time.time()
            record["last_ip"] = ip
            self._dirty_seen = True
            if time.monotonic() - self._last_seen_write >= LAST_SEEN_WRITE_SECONDS:
                self._last_seen_write = time.monotonic()
                write = True
        if write:
            try:
                self._write_devices()
            except OSError as e:
                env.log(f"bridge: could not save device activity: {e}")

    def revoke(self, device_id: str) -> bool:
        with self._lock:
            removed = self._devices.pop(device_id, None)
        if removed is None:
            return False
        self._write_devices()
        env.log(f"bridge: device {device_id} is no longer paired")
        return True

    def revoke_all(self) -> int:
        with self._lock:
            count = len(self._devices)
            self._devices.clear()
        self._write_devices()
        env.log(f"bridge: all {count} paired device(s) removed")
        return count

    def flush(self) -> None:
        with self._lock:
            dirty = self._dirty_seen
        if dirty:
            try:
                self._write_devices()
            except OSError:
                pass

    # ------------------------------------------------------------ pairing

    def select_interface(self, ip: str) -> bool:
        if ip not in netinfo.usable_addresses():
            return False
        with self._lock:
            self._selected_ip = ip
        env.save_state({"preferred_interface": ip})
        return True

    def _live_locked(self) -> bool:
        return self._pair_token is not None and time.time() < self._pair_expires

    def new_pairing(self, ip: str | None = None) -> dict:
        """Make a fresh one-time token (cancelling any earlier one)."""
        if ip:
            self.select_interface(ip)
        with self._lock:
            self._pair_token = secrets.token_urlsafe(24)
            self._pair_expires = time.time() + self.pair_ttl
            self._pair_wrong = 0
            self._pair_ip = self._selected_ip
        return self.pairing(mint=False)

    def pairing(self, mint: bool = True) -> dict | None:
        """{"payload", "matrix", "expires_in"} for the live token; with `mint`,
        a token is made when none is live."""
        with self._lock:
            if not self._live_locked():
                self._pair_token = None
                if not mint:
                    return None
                self._pair_token = secrets.token_urlsafe(24)
                self._pair_expires = time.time() + self.pair_ttl
                self._pair_wrong = 0
                self._pair_ip = self._selected_ip
            token, expires, chosen = self._pair_token, self._pair_expires, self._pair_ip
        urls = [f"https://{ip}:{self.port}" for ip in netinfo.ordered_addresses(chosen)]
        payload = {"v": 3, "name": self.name, "id": self.bridge_id, "urls": urls,
                   "fp": self.fingerprint, "pt": token, "exp": int(expires)}
        return {"payload": payload, "matrix": qr_matrix(json.dumps(payload, separators=(",", ":"))),
                "expires_in": max(0, int(math.ceil(expires - time.time())))}

    def claim(self, token, device_name, client_id, ip: str) -> dict | None:
        """Exchange the one-time token for a device key. None = refused (the
        same answer whether the token is unknown, expired or used)."""
        with self._lock:
            if not self._live_locked():
                self._pair_token = None
                return None
            if not isinstance(token, str) or not hmac.compare_digest(
                    token.encode("utf-8", "surrogateescape"), self._pair_token.encode("ascii")):
                self._pair_wrong += 1
                if self._pair_wrong >= MAX_WRONG_CLAIMS:
                    self._pair_token = None
                    env.log(f"bridge: pairing code cancelled after {MAX_WRONG_CLAIMS} wrong attempts")
                return None
            self._pair_token = None  # single use
        client_id = client_id.strip()[:100] if isinstance(client_id, str) else ""
        public, key = self.register_device(device_name, client_id, ip)
        with self._lock:
            self._last_paired = {"id": public["id"], "name": public["name"], "at": time.time()}
        env.log(f"bridge: paired device {public['id']} from {ip}")
        return {"ok": True, "hub": 2, "bridge_id": self.bridge_id, "name": self.name,
                "device_id": public["id"], "device_key": key, "addresses": self.addresses()}

    def last_paired(self) -> dict | None:
        with self._lock:
            return dict(self._last_paired) if self._last_paired else None


def qr_matrix(text: str) -> list[list[int]]:
    """The QR code of `text` as rows of 0/1 (quiet zone included); [] when the
    qrcode package is missing."""
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M

        code = qrcode.QRCode(error_correction=ERROR_CORRECT_M, border=4)
        code.add_data(text)
        code.make(fit=True)
        return [[1 if cell else 0 for cell in row] for row in code.get_matrix()]
    except Exception:  # noqa: BLE001 - the page then shows the manual fields
        return []
