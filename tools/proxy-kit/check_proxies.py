#!/usr/bin/env python3
"""Test a HOST:PORT:USERNAME:PASSWORD proxy list and cull the dead lines.

For each proxy it reports:
  status   HTTP status the target returned (any status means the proxy worked)
  ms       round-trip latency
  exit IP  the address the target saw, via --ip-url

It separates two different failures, which matters:
  proxy failure   407 / refused / timeout / TLS error -- the proxy is the problem
  target response any HTTP status, 403 included -- the proxy carried the request
A 403 from a retailer is not a dead proxy; it is a working proxy the site
declined. Both are reported, and only proxy failures count as dead.

Writes alive.txt and dead.txt next to the input list. Standard library only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import socket
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import socks5

# This script exists to prove a proxy works, so a request must never go
# direct. urllib's ProxyHandler.proxy_open() consults proxy_bypass(), which
# reads NO_PROXY and, on macOS/Windows, system network settings -- a bypassed
# request still returns 200 and would be scored as a healthy proxy. Disable it.
urllib.request.proxy_bypass = lambda host: False

DEFAULT_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


@dataclass
class Proxy:
    raw: str
    host: str
    port: int
    user: str | None = None
    password: str | None = None
    scheme: str = "http"

    @property
    def is_socks(self) -> bool:
        return self.scheme == "socks5"

    @property
    def url(self) -> str:
        if self.user:
            # Credentials go in the proxy URL; urllib passes them as
            # Proxy-Authorization on the CONNECT.
            return f"http://{self.user}:{self.password}@{self.host}:{self.port}"
        return f"http://{self.host}:{self.port}"

    @property
    def label(self) -> str:
        tag = "socks5 " if self.is_socks else ""
        return f"{tag}{self.host}:{self.port}"


@dataclass
class Result:
    proxy: Proxy
    ok: bool                 # proxy carried the request
    status: int | None = None
    latency_ms: int | None = None
    exit_ip: str | None = None
    error: str | None = None


SCHEME_PREFIX = re.compile(r"^(?P<scheme>socks5h?|http)://", re.IGNORECASE)


def parse_list(path: Path, default_scheme: str = "http") -> tuple[list[Proxy], list[str]]:
    """Parse HOST:PORT[:USER:PASS], honouring an optional scheme prefix.

    A prefix on the line wins over --scheme, so one file may mix protocols.
    socks5h:// is accepted as a synonym: this client always sends hostnames
    to the proxy, so remote DNS is the only behaviour on offer.
    """
    proxies: list[Proxy] = []
    bad: list[str] = []

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        scheme = default_scheme
        match = SCHEME_PREFIX.match(line)
        if match:
            found = match.group("scheme").lower()
            scheme = "socks5" if found.startswith("socks5") else "http"
            line = line[match.end():]

        # URL form, as build_proxies.py --url-format writes it:
        # user:pass@host:port -> host:port:user:pass
        if "@" in line:
            creds, _, hostport = line.rpartition("@")
            cred_parts = creds.split(":")
            hp_parts = hostport.split(":")
            if len(cred_parts) == 2 and len(hp_parts) == 2:
                line = f"{hp_parts[0]}:{hp_parts[1]}:{cred_parts[0]}:{cred_parts[1]}"
            else:
                bad.append(line)
                continue

        parts = line.split(":")
        try:
            if len(parts) == 4:
                proxies.append(
                    Proxy(line, parts[0], int(parts[1]), parts[2], parts[3], scheme)
                )
            elif len(parts) == 2:
                proxies.append(
                    Proxy(line, parts[0], int(parts[1]), scheme=scheme)
                )
            else:
                bad.append(line)
        except ValueError:
            bad.append(line)

    return proxies, bad


def _opener(proxy: Proxy) -> urllib.request.OpenerDirector:
    handler = urllib.request.ProxyHandler({"http": proxy.url, "https": proxy.url})
    # No redirect following: a 302 to a bot-check page is information, not noise.
    return urllib.request.build_opener(handler, NoRedirect())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _fetch(
    opener: urllib.request.OpenerDirector, url: str, timeout: float, ua: str
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read(4096)


def _fetch_via_socks(
    proxy: Proxy, url: str, timeout: float, ua: str
) -> tuple[int, bytes]:
    """GET url through a SOCKS5 tunnel, layering TLS and HTTP ourselves."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"unsupported target scheme {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise ValueError(f"no host in target URL {url!r}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    sock = socks5.connect(
        proxy_host=proxy.host,
        proxy_port=proxy.port,
        dest_host=host,
        dest_port=port,
        username=proxy.user,
        password=proxy.password,
        timeout=timeout,
    )

    try:
        if parts.scheme == "https":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=host)

        # Hand the live socket to http.client so its parser does the work.
        # Setting .sock means connect() is never called, so nothing reopens
        # a direct connection behind our back.
        netloc = host if parts.port is None else f"{host}:{port}"
        conn = http.client.HTTPConnection(netloc, timeout=timeout)
        conn.sock = sock
        # http.client does not follow redirects, matching the HTTP path.
        conn.request("GET", path, headers={"User-Agent": ua, "Accept": "*/*"})
        response = conn.getresponse()
        status = response.status
        body = response.read(4096)
        return status, body
    finally:
        try:
            sock.close()
        except OSError:
            pass


def check(proxy: Proxy, *, target: str, ip_url: str | None, timeout: float, ua: str) -> Result:
    if proxy.is_socks:
        return _check_socks(proxy, target=target, ip_url=ip_url, timeout=timeout, ua=ua)
    return _check_http(proxy, target=target, ip_url=ip_url, timeout=timeout, ua=ua)


def _check_socks(
    proxy: Proxy, *, target: str, ip_url: str | None, timeout: float, ua: str
) -> Result:
    started = time.perf_counter()
    try:
        status, _ = _fetch_via_socks(proxy, target, timeout, ua)
    except socks5.SocksAuthError as exc:
        # Proxy-level rejection, the SOCKS5 twin of HTTP 407.
        return Result(proxy, ok=False, error=f"socks5 auth rejected: {exc}")
    except socks5.SocksError as exc:
        return Result(proxy, ok=False, error=f"socks5: {exc}")
    except ssl.SSLError as exc:
        return Result(proxy, ok=False, error=f"tls: {exc}")
    except (socket.timeout, TimeoutError):
        return Result(proxy, ok=False, error="timeout")
    except OSError as exc:
        return Result(proxy, ok=False, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - report, never crash the sweep
        return Result(proxy, ok=False, error=f"{type(exc).__name__}: {exc}")

    latency = int((time.perf_counter() - started) * 1000)
    result = Result(proxy, ok=True, status=status, latency_ms=latency)

    if ip_url:
        try:
            _, body = _fetch_via_socks(proxy, ip_url, timeout, ua)
            result.exit_ip = body.decode("utf-8", "replace").strip()[:60]
        except Exception:  # noqa: BLE001 - exit IP is a nicety, not the verdict
            result.exit_ip = "?"

    return result


def _check_http(
    proxy: Proxy, *, target: str, ip_url: str | None, timeout: float, ua: str
) -> Result:
    opener = _opener(proxy)
    started = time.perf_counter()

    try:
        status, _ = _fetch(opener, target, timeout, ua)
    except urllib.error.HTTPError as exc:
        if exc.code == 407:
            # Proxy-level rejection, not the target: bad credentials, or an
            # IP-authorized endpoint this machine is not whitelisted on.
            return Result(proxy, ok=False, status=407, error="407 proxy auth rejected")
        # The target answered. The proxy did its job.
        latency = int((time.perf_counter() - started) * 1000)
        result = Result(proxy, ok=True, status=exc.code, latency_ms=latency)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            return Result(proxy, ok=False, error="timeout")
        if isinstance(reason, ssl.SSLError):
            return Result(proxy, ok=False, error=f"tls: {reason}")
        return Result(proxy, ok=False, error=str(reason))
    except (socket.timeout, TimeoutError):
        return Result(proxy, ok=False, error="timeout")
    except Exception as exc:  # noqa: BLE001 - report, never crash the sweep
        return Result(proxy, ok=False, error=f"{type(exc).__name__}: {exc}")
    else:
        latency = int((time.perf_counter() - started) * 1000)
        result = Result(proxy, ok=True, status=status, latency_ms=latency)

    if ip_url:
        try:
            _, body = _fetch(opener, ip_url, timeout, ua)
            result.exit_ip = body.decode("utf-8", "replace").strip()[:60]
        except Exception:  # noqa: BLE001 - exit IP is a nicety, not the verdict
            result.exit_ip = "?"

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_proxies.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("list", help="proxy list in HOST:PORT:USER:PASS format")
    parser.add_argument(
        "--target",
        default="https://example.com/",
        help="URL to request through each proxy (default example.com). "
             "Point this at the retailer you will actually run against.",
    )
    parser.add_argument(
        "--ip-url",
        default="https://api.ipify.org",
        help="echo service for the exit IP; pass '' to skip",
    )
    parser.add_argument(
        "--scheme",
        choices=("http", "socks5"),
        default="http",
        help="protocol for lines with no scheme prefix (default http). "
             "The four-part list format carries no protocol, so set this to "
             "match the protocol selected in the bot's proxy group.",
    )
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument(
        "--workers",
        type=int,
        default=10,
        help="concurrent checks (default 10; residential pools dislike more)",
    )
    parser.add_argument("--user-agent", default=DEFAULT_UA)
    parser.add_argument(
        "--max-latency",
        type=int,
        help="treat a working proxy slower than this (ms) as dead",
    )
    parser.add_argument(
        "--no-write", action="store_true", help="print only, write no files"
    )
    args = parser.parse_args(argv)

    list_path = Path(args.list)
    if not list_path.is_file():
        print(f"no such list: {list_path}", file=sys.stderr)
        return 1

    proxies, bad = parse_list(list_path, default_scheme=args.scheme)
    if bad:
        print(f"skipped {len(bad)} malformed line(s)", file=sys.stderr)
    if not proxies:
        print("no proxies to check", file=sys.stderr)
        return 1

    socks_count = sum(1 for p in proxies if p.is_socks)
    if socks_count and socks_count != len(proxies):
        mix = f"{socks_count} socks5 + {len(proxies) - socks_count} http"
    else:
        mix = "socks5" if socks_count else "http"
    print(f"checking {len(proxies)} proxies ({mix}) against {args.target} "
          f"({args.workers} at a time, {args.timeout:g}s timeout)\n")

    results: list[Result] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                check,
                p,
                target=args.target,
                ip_url=args.ip_url or None,
                timeout=args.timeout,
                ua=args.user_agent,
            ): p
            for p in proxies
        }
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results.append(result)
            if result.ok:
                slow = (
                    args.max_latency
                    and result.latency_ms
                    and result.latency_ms > args.max_latency
                )
                mark = "SLOW" if slow else "ok  "
                exit_ip = f"  exit {result.exit_ip}" if result.exit_ip else ""
                print(
                    f"{mark} {result.proxy.label:<34} "
                    f"{result.status}  {result.latency_ms:>5} ms{exit_ip}"
                )
            else:
                print(f"DEAD {result.proxy.label:<34} {result.error}")

    results.sort(key=lambda r: (not r.ok, r.latency_ms or 10**9))

    def is_alive(r: Result) -> bool:
        if not r.ok:
            return False
        if args.max_latency and r.latency_ms and r.latency_ms > args.max_latency:
            return False
        return True

    alive = [r for r in results if is_alive(r)]
    dead = [r for r in results if not is_alive(r)]

    print(f"\n{len(alive)} usable, {len(dead)} culled, {len(results)} checked")

    if alive:
        fastest = alive[0]
        median = alive[len(alive) // 2]
        print(
            f"fastest {fastest.latency_ms} ms, median {median.latency_ms} ms"
        )
    statuses: dict[int, int] = {}
    for r in results:
        if r.ok and r.status is not None:
            statuses[r.status] = statuses.get(r.status, 0) + 1
    if statuses:
        shown = ", ".join(f"{code}: {n}" for code, n in sorted(statuses.items()))
        print(f"target responses -> {shown}")
        non_200 = {c: n for c, n in statuses.items() if c != 200}
        if non_200:
            print(
                "  a non-200 means the proxy connected and the site answered; "
                "judge the site's response separately from proxy health"
            )

    if not args.no_write:
        alive_path = list_path.with_name("alive.txt")
        dead_path = list_path.with_name("dead.txt")
        alive_path.write_text(
            "\n".join(r.proxy.raw for r in alive) + ("\n" if alive else ""),
            encoding="utf-8",
        )
        dead_path.write_text(
            "\n".join(f"{r.proxy.raw}  # {r.error or f'{r.latency_ms} ms'}" for r in dead)
            + ("\n" if dead else ""),
            encoding="utf-8",
        )
        for p in (alive_path, dead_path):
            try:
                p.chmod(0o600)
            except OSError:
                pass
        print(f"\nwrote {alive_path} and {dead_path}")

    return 0 if alive else 2


if __name__ == "__main__":
    raise SystemExit(main())
