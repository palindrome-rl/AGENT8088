"""Which addresses can a phone use to reach this computer?

Standard library only. `psutil` (an engine dependency, so normally present in
the same environment) is used when importable to see every interface and to
leave out virtual host-only adapters; without it the list comes from the
routing table and the host name alone.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time

_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale and carrier-grade NAT
_PRIVATE = tuple(ipaddress.ip_network(n) for n in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
# Adapters that exist only between this computer and its own virtual machines or
# containers; a phone can never reach them.
_VIRTUAL_NAMES = ("vethernet", "wsl", "docker", "br-", "veth", "virbr", "virtualbox",
                  "vmware", "vmnet", "hyper-v", "loopback", "podman", "lxc")

TEST_ADDRESSES_ENV = "AGENT8088_BRIDGE_TEST_ADDRESSES"

_cache_lock = threading.Lock()
_cache: tuple[float, list[str]] | None = None
_CACHE_SECONDS = 20.0


def _route_ip(target: str) -> str | None:
    """Local address the OS would use to reach `target`. No packet is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 80))
            return s.getsockname()[0]
    except OSError:
        return None


def primary_ip() -> str:
    """Best-effort address of the default route (the old `lan_ip`)."""
    found = _route_ip("192.0.2.1")  # TEST-NET-1; never actually sent
    if found and not found.startswith("127."):
        return found
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def _usable(text: str) -> ipaddress.IPv4Address | None:
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return None
    return ip


def _rank(ip: ipaddress.IPv4Address) -> int:
    if any(ip in net for net in _PRIVATE):
        return 0  # home / office network
    if ip in _CGNAT:
        return 1  # Tailscale (or another CGNAT-range VPN)
    return 2      # anything else that is configured on an interface


def _interface_addresses() -> tuple[list[str], set[str]]:
    """(addresses on real, running interfaces; addresses to leave out)."""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - optional
        return [], set()
    keep: list[str] = []
    skip: set[str] = set()
    try:
        stats = psutil.net_if_stats()
        for name, entries in psutil.net_if_addrs().items():
            lowered = name.lower()
            virtual = any(mark in lowered for mark in _VIRTUAL_NAMES)
            up = stats[name].isup if name in stats else True
            for entry in entries:
                if entry.family != socket.AF_INET or not entry.address:
                    continue
                if virtual or not up:
                    skip.add(entry.address)
                else:
                    keep.append(entry.address)
    except Exception:  # noqa: BLE001 - never let discovery break pairing
        return [], set()
    return keep, skip


def usable_addresses(refresh: bool = False) -> list[str]:
    """Every IPv4 address worth trying from a phone, best guess first:
    home/office network addresses (the default route's first), then
    100.64.0.0/10 (Tailscale), then anything else. Loopback and link-local
    addresses are never listed."""
    global _cache
    forced = os.environ.get(TEST_ADDRESSES_ENV, "").strip()
    if forced:  # tests: pretend the computer has exactly these addresses
        return [text for text in (part.strip() for part in forced.split(","))
                if text and _usable(text) is not None]
    with _cache_lock:
        if not refresh and _cache and time.monotonic() - _cache[0] < _CACHE_SECONDS:
            return list(_cache[1])

    candidates: list[str] = []
    primary = _route_ip("192.0.2.1")
    if primary:
        candidates.append(primary)
    # 100.100.100.100 is Tailscale's own resolver: when Tailscale is up, the
    # route to it leaves through the tailnet interface and reveals its address.
    tailnet = _route_ip("100.100.100.100")
    interface_ips, excluded = _interface_addresses()
    candidates.extend(interface_ips)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.append(info[4][0])
    except OSError:
        pass
    tail_ip = _usable(tailnet) if tailnet else None
    if tail_ip is not None and tail_ip in _CGNAT:
        candidates.append(tailnet)  # only counts when it really is a tailnet address

    seen: set[str] = set()
    ranked: list[tuple[int, int, str]] = []
    for position, text in enumerate(candidates):
        ip = _usable(text)
        if ip is None or text in seen:
            continue
        if text in excluded and text != primary:
            continue
        seen.add(text)
        ranked.append((_rank(ip), position, text))
    ranked.sort()
    result = [text for _, _, text in ranked]
    with _cache_lock:
        _cache = (time.monotonic(), result)
    return list(result)


def kind_of(text: str) -> str:
    """"lan" (home/office network), "vpn" (Tailscale / CGNAT range) or "other"."""
    ip = _usable(text)
    if ip is None:
        return "other"
    return ("lan", "vpn", "other")[_rank(ip)]


def _interface_names() -> dict[str, str]:
    """address -> adapter name, when psutil can tell."""
    try:
        import psutil
        names: dict[str, str] = {}
        for name, entries in psutil.net_if_addrs().items():
            for entry in entries:
                if entry.family == socket.AF_INET and entry.address:
                    names.setdefault(entry.address, name)
        return names
    except Exception:  # noqa: BLE001 - optional
        return {}


def interfaces(selected: str = "") -> list[dict]:
    """The usable addresses with a label a person recognises, for the chooser
    on the pairing page. `selected` (or else the first one) is marked."""
    addresses = usable_addresses()
    names = _interface_names()
    chosen = selected if selected in addresses else (addresses[0] if addresses else "")
    described = {"lan": "home or office network", "vpn": "VPN (Tailscale)", "other": "other network"}
    out = []
    for ip in addresses:
        kind = kind_of(ip)
        name = names.get(ip, "")
        label = f"{name} ({described[kind]})" if name else described[kind]
        out.append({"ip": ip, "label": label, "kind": kind, "selected": ip == chosen})
    return out


def ordered_addresses(selected: str = "") -> list[str]:
    """usable_addresses() with the chosen interface moved to the front."""
    addresses = usable_addresses()
    if selected in addresses:
        addresses.remove(selected)
        addresses.insert(0, selected)
    return addresses


def is_local_host(host: str) -> bool:
    """True for a loopback or private-network host (a model server on this
    computer or on the home/office network)."""
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local
                or (ip.version == 4 and ip in _CGNAT))
