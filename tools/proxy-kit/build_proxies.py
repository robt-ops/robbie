#!/usr/bin/env python3
"""Build bot-ready proxy lists in HOST:PORT:USERNAME:PASSWORD format.

Two modes:

  generate     Expand a provider endpoint into N sticky-session lines
               (Oxylabs ISP / Residential, or any provider whose session ID
               lives in the username field).

  convert      Normalize an existing list (Webshare download, mixed formats)
               into the four-part format Cyber and Stellar import.

  from-config  Do both for several pools at once, from a JSON file.

Passwords are never taken as plain CLI arguments by default: use
--password-env VAR, or let the script prompt. Generated files hold
credentials in plaintext -- they are gitignored here; keep them that way.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import random
import re
import string
import sys
from pathlib import Path

SESSION_ALPHABET = string.ascii_lowercase + string.digits


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def expand_ports(spec: str) -> list[int]:
    """'7777' -> [7777]; '10000-10004' -> [10000..10004]; '7777,8888' -> both."""
    ports: list[int] = []
    for chunk in str(spec).split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            lo_s, _, hi_s = chunk.partition("-")
            lo, hi = int(lo_s), int(hi_s)
            if lo > hi:
                raise ValueError(f"port range {chunk!r} runs backwards")
            ports.extend(range(lo, hi + 1))
        else:
            ports.append(int(chunk))
    for p in ports:
        if not 1 <= p <= 65535:
            raise ValueError(f"port {p} out of range")
    if not ports:
        raise ValueError("no ports given")
    return ports


def make_session_id(length: int, rng: random.Random) -> str:
    return "".join(rng.choice(SESSION_ALPHABET) for _ in range(length))


def render_username(template: str, *, session: str, index: int) -> str:
    """Fill {session} / {index} in a username template.

    Verify the exact syntax your provider expects in its dashboard -- the
    session keyword and TTL parameter differ between providers and between
    an ISP and a residential product on the same provider.
    """
    try:
        return template.format(session=session, index=index)
    except KeyError as exc:
        raise ValueError(
            f"username template uses unknown placeholder {exc}; "
            "only {session} and {index} are supported"
        ) from exc


def redact(line: str) -> str:
    """Mask anything that could be a credential before printing a line.

    Rejected lines are echoed so the user can fix them, but a malformed line
    may still hold a real password -- terminals get scrolled back, piped into
    logs and pasted into chats, so only the host:port shape is shown.
    """
    line = line.strip()
    parts = re.split(r"[:@,\s]+", line)
    if len(parts) >= 2:
        return f"{parts[0]}:{parts[1]}:<redacted>" if len(parts) > 2 else f"{parts[0]}:{parts[1]}"
    return "<redacted>"


def resolve_password(*, password_env: str | None, pool_name: str) -> str:
    if password_env:
        value = os.environ.get(password_env)
        if not value:
            raise SystemExit(
                f"env var {password_env} is empty or unset (pool {pool_name!r})"
            )
        return value
    if not sys.stdin.isatty():
        raise SystemExit(
            f"no password for pool {pool_name!r}: pass --password-env VAR "
            "(stdin is not a terminal, so prompting is not possible)"
        )
    return getpass.getpass(f"Password for pool {pool_name!r}: ")


# --------------------------------------------------------------------------
# generate
# --------------------------------------------------------------------------

def generate_lines(
    *,
    host: str,
    ports: list[int],
    username_template: str,
    password: str,
    count: int,
    session_length: int,
    seed: int | None = None,
) -> list[str]:
    """One line per session, cycling through ports."""
    rng = random.Random(seed)
    seen_sessions: set[str] = set()
    lines: list[str] = []

    # With no {session} and no {index}, every line differs only by port, so
    # asking for more lines than ports can only yield exact duplicates.
    varies_per_line = "{session}" in username_template or "{index}" in username_template
    if not varies_per_line and count > len(ports):
        print(
            f"  note: username is identical on every line, so {count} lines over "
            f"{len(ports)} port(s) would duplicate; capping at {len(ports)}",
            file=sys.stderr,
        )
        count = len(ports)

    for i in range(count):
        if "{session}" in username_template:
            for _ in range(100):
                session = make_session_id(session_length, rng)
                if session not in seen_sessions:
                    break
            else:
                raise RuntimeError(
                    "could not find an unused session ID; raise --session-length"
                )
            seen_sessions.add(session)
        else:
            session = ""
        username = render_username(username_template, session=session, index=i + 1)
        port = ports[i % len(ports)]
        lines.append(f"{host}:{port}:{username}:{password}")

    return lines


# --------------------------------------------------------------------------
# convert
# --------------------------------------------------------------------------

HOSTPORT = r"(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5})"
CREDS = r"(?P<user>[^:@\s]+):(?P<pw>[^:@\s]+)"

CONVERT_PATTERNS = [
    # host:port:user:pass  (already the target format)
    re.compile(rf"^{HOSTPORT}:{CREDS}$"),
    # user:pass@host:port
    re.compile(rf"^{CREDS}@{HOSTPORT}$"),
    # host:port@user:pass
    re.compile(rf"^{HOSTPORT}@{CREDS}$"),
    # host:port  (no auth)
    re.compile(rf"^{HOSTPORT}$"),
]


def convert_line(raw: str) -> str | None:
    """Normalize one line to host:port:user:pass, or None if unparseable."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None

    # strip a scheme if present
    line = re.sub(r"^\w+://", "", line)
    # tolerate whitespace- or comma-separated fields
    line = re.sub(r"[,\s]+", ":", line.strip())
    # collapse the accidental double colon that an @ -> : rewrite can leave
    line = re.sub(r":{2,}", ":", line)

    for pattern in CONVERT_PATTERNS:
        m = pattern.match(line)
        if m:
            g = m.groupdict()
            port = int(g["port"])
            if not 1 <= port <= 65535:
                return None
            if g.get("user"):
                return f"{g['host']}:{port}:{g['user']}:{g['pw']}"
            return f"{g['host']}:{port}"
    return None


def convert_lines(raw_lines: list[str]) -> tuple[list[str], list[str]]:
    """Return (normalized, rejected). Order preserved, duplicates dropped."""
    out: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()

    for raw in raw_lines:
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        norm = convert_line(raw)
        if norm is None:
            rejected.append(raw.strip())
            continue
        if norm in seen:
            continue
        seen.add(norm)
        out.append(norm)

    return out, rejected


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

def to_url(line: str, scheme: str) -> str:
    """Rewrite host:port:user:pass as scheme://user:pass@host:port.

    The four-part format is what the bots import; URL form is for tools that
    take a proxy URL (curl, requests, most libraries).
    """
    parts = line.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"
    if len(parts) == 2:
        return f"{scheme}://{parts[0]}:{parts[1]}"
    return line


def write_pool(out_dir: Path, name: str, lines: list[str]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.proxies.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def finish(
    *, out_dir: Path, name: str, lines: list[str], scheme: str, url_format: bool
) -> Path:
    if url_format:
        lines = [to_url(ln, scheme) for ln in lines]
    path = write_pool(out_dir, name, lines)
    print(f"{name}: wrote {len(lines)} proxies -> {path}")
    # The four-part format carries no protocol, so the bot's proxy group and
    # the checker both have to be told which one this pool speaks.
    flag = " --scheme socks5" if scheme == "socks5" else ""
    print(f"  verify with: python3 check_proxies.py {path}{flag} --target <retailer-url>")
    if scheme == "socks5" and not url_format:
        print("  set the proxy group's protocol to SOCKS5 in the bot")
    return path


def cmd_generate(args: argparse.Namespace) -> int:
    password = resolve_password(password_env=args.password_env, pool_name=args.name)
    lines = generate_lines(
        host=args.host,
        ports=expand_ports(args.ports),
        username_template=args.username,
        password=password,
        count=args.count,
        session_length=args.session_length,
        seed=args.seed,
    )
    finish(
        out_dir=Path(args.out),
        name=args.name,
        lines=lines,
        scheme=args.scheme,
        url_format=args.url_format,
    )
    if "{session}" not in args.username:
        print(
            "  note: username template has no {session} placeholder, so every "
            "line shares one session. Fine for static ISP, wrong for residential."
        )
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    raw = Path(args.infile).read_text(encoding="utf-8").splitlines()
    lines, rejected = convert_lines(raw)
    if not lines:
        print(f"{args.name}: nothing parseable in {args.infile}", file=sys.stderr)
        return 1
    finish(
        out_dir=Path(args.out),
        name=args.name,
        lines=lines,
        scheme=args.scheme,
        url_format=args.url_format,
    )
    no_auth = [ln for ln in lines if ln.count(":") == 1]
    if no_auth:
        print(f"  note: {len(no_auth)} line(s) carry no username/password")
    if rejected:
        print(f"  skipped {len(rejected)} unparseable line(s):", file=sys.stderr)
        for bad in rejected[:5]:
            print(f"    {redact(bad)}", file=sys.stderr)
        if len(rejected) > 5:
            print(f"    ... and {len(rejected) - 5} more", file=sys.stderr)
    return 0


def cmd_from_config(args: argparse.Namespace) -> int:
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    pools = config.get("pools")
    if not isinstance(pools, list) or not pools:
        print("config has no 'pools' array", file=sys.stderr)
        return 1

    out_dir = Path(args.out)
    failures = 0

    for pool in pools:
        name = pool.get("name")
        if not name:
            print("skipping a pool with no 'name'", file=sys.stderr)
            failures += 1
            continue
        try:
            if pool.get("source_file"):
                raw = Path(pool["source_file"]).read_text(encoding="utf-8").splitlines()
                lines, rejected = convert_lines(raw)
                if rejected:
                    print(
                        f"{name}: skipped {len(rejected)} unparseable line(s)",
                        file=sys.stderr,
                    )
            else:
                password = resolve_password(
                    password_env=pool.get("password_env"), pool_name=name
                )
                lines = generate_lines(
                    host=pool["host"],
                    ports=expand_ports(pool.get("ports", pool.get("port"))),
                    username_template=pool["username_template"],
                    password=password,
                    count=int(pool.get("count", 25)),
                    session_length=int(pool.get("session_length", 8)),
                    seed=pool.get("seed"),
                )
            if not lines:
                print(f"{name}: produced no proxies", file=sys.stderr)
                failures += 1
                continue
            scheme = str(pool.get("scheme", "http")).lower()
            if scheme not in ("http", "socks5"):
                raise ValueError(f"scheme must be http or socks5, got {scheme!r}")
            finish(
                out_dir=out_dir,
                name=name,
                lines=lines,
                scheme=scheme,
                url_format=bool(pool.get("url_format", False)),
            )
        except (KeyError, ValueError, OSError, SystemExit) as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            failures += 1

    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_proxies.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    g = sub.add_parser("generate", help="expand an endpoint into N session lines")
    g.add_argument("--name", required=True, help="pool name; sets the output filename")
    g.add_argument("--host", required=True, help="e.g. pr.oxylabs.io")
    g.add_argument("--ports", required=True, help="7777 | 10000-10049 | 7777,8888")
    g.add_argument(
        "--username",
        required=True,
        help="username template; {session} is replaced per line, {index} is 1..count",
    )
    g.add_argument("--password-env", help="env var holding the password")
    g.add_argument("--count", type=int, default=25, help="how many lines (default 25)")
    g.add_argument("--session-length", type=int, default=8)
    g.add_argument("--seed", type=int, help="reproducible session IDs")
    g.add_argument("--out", default="out", help="output directory (default out/)")
    g.add_argument(
        "--scheme",
        choices=("http", "socks5"),
        default="http",
        help="protocol this pool speaks; shown in the verify hint and used "
             "as the URL scheme with --url-format (default http)",
    )
    g.add_argument(
        "--url-format",
        action="store_true",
        help="write scheme://user:pass@host:port instead of the four-part "
             "format; for tools that take a proxy URL, not for bot import",
    )
    g.set_defaults(func=cmd_generate)

    c = sub.add_parser("convert", help="normalize an existing list")
    c.add_argument("--name", required=True)
    c.add_argument("--in", dest="infile", required=True, help="raw list to convert")
    c.add_argument("--out", default="out")
    c.add_argument(
        "--scheme",
        choices=("http", "socks5"),
        default="http",
        help="protocol this pool speaks; shown in the verify hint and used "
             "as the URL scheme with --url-format (default http)",
    )
    c.add_argument(
        "--url-format",
        action="store_true",
        help="write scheme://user:pass@host:port instead of the four-part "
             "format; for tools that take a proxy URL, not for bot import",
    )
    c.set_defaults(func=cmd_convert)

    f = sub.add_parser("from-config", help="build every pool in a JSON config")
    f.add_argument("config")
    f.add_argument("--out", default="out")
    f.set_defaults(func=cmd_from_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
