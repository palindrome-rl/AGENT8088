"""Everything Mobile Access consists of, started and stopped as one thing:
the security state (certificate, devices, pairing), the TLS bridge, the sync
service and the loopback admin listener with the pairing page."""
from __future__ import annotations

from . import env
from .admin import AdminServer, EngineState
from .mobile import MobileProxy
from .security import BridgeSecurity
from .sync import SyncService


class Bridge:
    def __init__(self, hub, upstream_port: int, mobile_port: int, engine: EngineState,
                 on_shutdown=None, admin: AdminServer | None = None,
                 listen_host: str = "0.0.0.0"):
        self.hub = hub
        self.mobile_port = mobile_port
        self.security = BridgeSecurity(mobile_port)
        self.sync = SyncService(hub, self.security) if hub is not None else None
        self.proxy = MobileProxy(upstream_port, listen_port=mobile_port, hub=hub,
                                 listen_host=listen_host, security=self.security, sync=self.sync)
        # An admin listener that is already up (started to ask for the engine
        # folder) is adopted, so the page the person has open keeps working.
        self.admin = admin or AdminServer(None, engine, mobile_port, on_shutdown=on_shutdown)
        self._owns_admin = admin is None

    def start(self) -> None:
        if self.hub is not None:
            self.hub.security = self.security
        self.proxy.start()
        try:
            if self.sync is not None:
                self.sync.start()
            self.admin.security = self.security
            self.admin.mobile_port = self.mobile_port
            if self.admin.running:
                self.admin.refresh_files()
            else:
                self.admin.start()
        except Exception:
            self.stop()
            raise
        env.log(f"bridge {self.security.bridge_id} ready; certificate fingerprint "
                f"{self.security.fingerprint[:16]}..., {len(self.security.devices())} paired device(s)")

    def stop(self) -> None:
        self.proxy.stop()
        if self.sync is not None:
            self.sync.stop()
        self.admin.stop()
        if self.hub is not None and self.hub.security is self.security:
            self.hub.security = None

    @property
    def running(self) -> bool:
        return self.proxy.running

    @property
    def listen_port(self) -> int:
        return self.mobile_port
