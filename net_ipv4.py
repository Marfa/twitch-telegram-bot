"""Resolve outbound hostnames over IPv4 only.

The VPS has no global IPv6 route. Dual-stack lookups still return AAAA records,
and a failed connect reports the last address tried: ``[Errno 101] Network is
unreachable``. That hides the IPv4 error that actually stopped the request.
"""

from __future__ import annotations

import socket

_installed = False
_orig_getaddrinfo = socket.getaddrinfo


def install_ipv4_getaddrinfo() -> None:
    """Make AF_UNSPEC lookups return IPv4 addresses. Explicit IPv6 stays unchanged."""
    global _installed
    if _installed:
        return

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family in (0, socket.AF_UNSPEC):
            family = socket.AF_INET
        return _orig_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    _installed = True
