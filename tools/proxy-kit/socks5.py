"""Minimal SOCKS5 client (RFC 1928) with username/password auth (RFC 1929).

urllib has no SOCKS support and PySocks is not in the standard library, so
proxy-kit speaks the protocol directly and keeps its "nothing to install"
promise.

connect() returns a plain connected socket, tunneled to the destination. The
caller layers TLS and HTTP on top, so there is no proxy-bypass logic anywhere
in this path to silently send a request direct.

Hostnames are sent to the proxy as hostnames (ATYP=DOMAINNAME), not resolved
locally -- the remote-DNS behaviour usually written socks5h://. Resolving
locally would leak the lookup past the proxy and can route to a different
host than the proxy would have reached.
"""

from __future__ import annotations

import socket
import struct

SOCKS_VERSION = 0x05
AUTH_VERSION = 0x01

METHOD_NONE = 0x00
METHOD_USERPASS = 0x02
METHOD_UNACCEPTABLE = 0xFF

CMD_CONNECT = 0x01

ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04

# RFC 1928 section 6.
REPLY_CODES = {
    0x00: "succeeded",
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by ruleset",
    0x03: "network unreachable",
    0x04: "host unreachable",
    0x05: "connection refused",
    0x06: "TTL expired",
    0x07: "command not supported",
    0x08: "address type not supported",
}


class SocksError(Exception):
    """A SOCKS-level failure: the proxy is the problem, not the target."""


class SocksAuthError(SocksError):
    """Credentials rejected -- the SOCKS5 analogue of HTTP 407."""


def _recv_exactly(sock: socket.socket, count: int) -> bytes:
    """Read exactly count bytes, or raise. Short reads are a protocol error."""
    chunks: list[bytes] = []
    remaining = count
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise SocksError(
                f"proxy closed the connection after {count - remaining} of "
                f"{count} expected bytes"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _negotiate_method(
    sock: socket.socket, *, has_credentials: bool
) -> int:
    methods = [METHOD_NONE]
    if has_credentials:
        methods.append(METHOD_USERPASS)

    sock.sendall(bytes([SOCKS_VERSION, len(methods), *methods]))
    try:
        version, method = _recv_exactly(sock, 2)
    except (socket.timeout, TimeoutError):
        # Confusing an HTTP port for a SOCKS port is the most common setup
        # mistake, and an HTTP proxy sent a SOCKS greeting usually just waits
        # for a request line it will never get. A bare "timeout" sends people
        # hunting a network fault instead of a one-word config fix.
        raise SocksError(
            "no reply to the SOCKS5 greeting; if this port is an HTTP "
            "proxy, use --scheme http"
        ) from None

    if version != SOCKS_VERSION:
        hint = (
            "looks like an HTTP proxy -- use --scheme http"
            if version == 0x48  # 'H', as in "HTTP/1.1 400 ..."
            else "an HTTP proxy on this port needs --scheme http"
        )
        raise SocksError(f"not a SOCKS5 proxy (replied version {version}); {hint}")
    if method == METHOD_UNACCEPTABLE:
        raise SocksAuthError(
            "proxy rejected every offered auth method"
            + ("" if has_credentials else " (no credentials were supplied)")
        )
    if method not in (METHOD_NONE, METHOD_USERPASS):
        raise SocksError(f"proxy chose unsupported auth method {method:#04x}")
    return method


def _authenticate(sock: socket.socket, username: str, password: str) -> None:
    user_bytes = username.encode("utf-8")
    pass_bytes = password.encode("utf-8")
    # RFC 1929 length fields are a single octet each.
    if not 1 <= len(user_bytes) <= 255:
        raise SocksError("username must be 1-255 bytes for SOCKS5 auth")
    if not 1 <= len(pass_bytes) <= 255:
        raise SocksError("password must be 1-255 bytes for SOCKS5 auth")

    sock.sendall(
        bytes([AUTH_VERSION, len(user_bytes)])
        + user_bytes
        + bytes([len(pass_bytes)])
        + pass_bytes
    )
    _, status = _recv_exactly(sock, 2)
    if status != 0x00:
        raise SocksAuthError(f"credentials rejected (status {status:#04x})")


def _read_bound_address(sock: socket.socket) -> None:
    """Consume the BND.ADDR/BND.PORT tail so the stream starts clean."""
    atyp = _recv_exactly(sock, 1)[0]
    if atyp == ATYP_IPV4:
        _recv_exactly(sock, 4)
    elif atyp == ATYP_IPV6:
        _recv_exactly(sock, 16)
    elif atyp == ATYP_DOMAIN:
        length = _recv_exactly(sock, 1)[0]
        _recv_exactly(sock, length)
    else:
        raise SocksError(f"proxy returned unknown address type {atyp:#04x}")
    _recv_exactly(sock, 2)  # port


def connect(
    *,
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    username: str | None = None,
    password: str | None = None,
    timeout: float = 15.0,
) -> socket.socket:
    """Open a SOCKS5 tunnel and return the socket, ready for TLS or HTTP."""
    host_bytes = dest_host.encode("idna")
    if len(host_bytes) > 255:
        raise SocksError("destination hostname is too long for SOCKS5")

    sock = socket.create_connection((proxy_host, proxy_port), timeout)
    try:
        sock.settimeout(timeout)
        has_credentials = bool(username and password)
        method = _negotiate_method(sock, has_credentials=has_credentials)

        if method == METHOD_USERPASS:
            _authenticate(sock, username or "", password or "")
        elif has_credentials:
            # The proxy waved us through. Not an error, but worth knowing:
            # an endpoint that ignores credentials is usually IP-authorized,
            # so it will behave differently from another machine.
            pass

        sock.sendall(
            bytes([SOCKS_VERSION, CMD_CONNECT, 0x00, ATYP_DOMAIN, len(host_bytes)])
            + host_bytes
            + struct.pack("!H", dest_port)
        )

        version, reply, _reserved = _recv_exactly(sock, 3)
        if version != SOCKS_VERSION:
            raise SocksError(f"bad reply version {version} from proxy")
        if reply != 0x00:
            raise SocksError(
                REPLY_CODES.get(reply, f"unknown SOCKS reply {reply:#04x}")
            )
        _read_bound_address(sock)
    except BaseException:
        sock.close()
        raise

    return sock
