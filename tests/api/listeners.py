"""A socket that holds a port the way the API's serve() binds it, for the port-in-use tests."""

from __future__ import annotations

import socket


def listening_on_all_interfaces(port: int = 0) -> socket.socket:
    """A listener on every interface, as serve() binds them (one dual-stack socket)."""
    sock = socket.socket(socket.AF_INET6)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind(("::", port))
    sock.listen()
    return sock
