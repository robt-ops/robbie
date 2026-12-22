#!/usr/bin/env python3
"""Loopback self-test: runs the real SOCKS5 and HTTP paths against local
servers, so the protocol code is exercised on this machine's Python, not
just imported. No external network, no credentials.

    python3 -B selftest.py

Needs to bind 127.0.0.1 sockets, so it will not run inside a sandbox that
forbids listening sockets (a Claude Code cloud session attached to a
machine, for instance) -- run it from a normal shell.
"""
import socket
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

ORIGIN_PORT = 18099
SOCKS_PORT = 11080
USER, PASSWORD = b"suser", b"spass"


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b"denied" if self.path == "/blocked" else b"hello"
        code = 403 if self.path == "/blocked" else 200
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Threaded(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def recvn(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("short read")
        buf += chunk
    return buf


def relay(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass


def socks_client(client):
    try:
        recvn(client, 1)
        nmethods = recvn(client, 1)[0]
        methods = set(recvn(client, nmethods))
        if 0x02 not in methods:
            client.sendall(b"\x05\xff")
            return
        client.sendall(b"\x05\x02")
        recvn(client, 1)
        ulen = recvn(client, 1)[0]
        user = recvn(client, ulen)
        plen = recvn(client, 1)[0]
        pw = recvn(client, plen)
        if (user, pw) != (USER, PASSWORD):
            client.sendall(b"\x01\x01")
            return
        client.sendall(b"\x01\x00")

        recvn(client, 3)
        atyp = recvn(client, 1)[0]
        if atyp == 0x01:
            host = socket.inet_ntoa(recvn(client, 4))
        else:
            host = recvn(client, recvn(client, 1)[0]).decode()
        port = struct.unpack("!H", recvn(client, 2))[0]
        try:
            upstream = socket.create_connection((host, port), 10)
        except OSError:
            client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
            return
        client.sendall(
            b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 1080)
        )
        threading.Thread(target=relay, args=(client, upstream), daemon=True).start()
        relay(upstream, client)
    except (OSError, ConnectionError):
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def socks_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", SOCKS_PORT))
    srv.listen(32)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=socks_client, args=(conn,), daemon=True).start()


def main():
    threading.Thread(
        target=Threaded(("127.0.0.1", ORIGIN_PORT), Origin).serve_forever, daemon=True
    ).start()
    threading.Thread(target=socks_server, daemon=True).start()

    import check_proxies

    with open("selftest-list.txt", "w") as fh:
        fh.write(
            "127.0.0.1:%d:suser:spass\n"
            "127.0.0.1:%d:wrong:wrong\n"
            "127.0.0.1:9:suser:spass\n" % (SOCKS_PORT, SOCKS_PORT)
        )

    print("=== SOCKS5 over loopback: good creds, bad creds, dead port ===")
    rc = check_proxies.main(
        [
            "selftest-list.txt",
            "--scheme", "socks5",
            "--target", "http://127.0.0.1:%d/" % ORIGIN_PORT,
            "--ip-url", "",
            "--timeout", "8",
            "--workers", "3",
            "--no-write",
        ]
    )
    print("\n=== target 403 must count as a WORKING proxy ===")
    with open("selftest-one.txt", "w") as fh:
        fh.write("127.0.0.1:%d:suser:spass\n" % SOCKS_PORT)
    check_proxies.main(
        [
            "selftest-one.txt",
            "--scheme", "socks5",
            "--target", "http://127.0.0.1:%d/blocked" % ORIGIN_PORT,
            "--ip-url", "",
            "--timeout", "8",
            "--no-write",
        ]
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())
