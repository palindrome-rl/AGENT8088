"""Mobile access: the bridge the Agent8088 mobile app pairs with.

`agent8088 --mobile` starts it. It serves the phone over TLS with a pinned,
self-signed certificate, pairs phones by one-time QR code (each phone gets its
own key), runs further named agents as their own engine processes (the hub),
and forwards each phone request to the matching engine's web interface (API v1,
docs/api/CHANGELOG.md). Built by the Agent8088 mobile team; see
docs/mobile/README.md.
"""

__version__ = "0.5.0"
APP_NAME = "Agent8088 Mobile"
