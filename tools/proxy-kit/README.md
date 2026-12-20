# proxy-kit

Build and verify proxy lists in the `HOST:PORT:USERNAME:PASSWORD` format that
Cyber AIO and Stellar AIO import, then cull the dead lines before they ever get
assigned to a task.

Python 3.9+, standard library only. Nothing to install — including SOCKS5,
which is implemented directly from RFC 1928/1929 in `socks5.py` rather than
pulling in PySocks.

---

## Security

**The generated lists are secret material.** Every line contains your provider
password in plaintext. Four layers keep them out of the repo:

| Layer | What it does |
|---|---|
| `.gitignore` | Hides `out/`, `*.proxies.txt`, `alive.txt`, `dead.txt`, `pools.json` |
| `chmod 600` | Generated files are readable only by you |
| `hooks/pre-commit` | Blocks a commit whose staged *content* looks like `host:port:user:pass`, wherever the file lives |
| No plain `--password` flag | Passwords come from an env var or an interactive prompt, never a CLI argument (shell history, `ps` output) |

Install the commit guard once, from the repo root:

```bash
ln -sf ../../tools/proxy-kit/hooks/pre-commit .git/hooks/pre-commit
```

Set a password without writing it to shell history — note the leading space
and `read -s`:

```bash
 read -rs OXY_RESI_PASS && export OXY_RESI_PASS
```

Terminal output never echoes a password: the checker logs `host:port` only, and
rejected lines are redacted to `host:port:<redacted>`.

**If a credential ever lands in a commit, rotate it at the provider.** Deleting
the file in a later commit does not remove it from git history.

---

## Prove it works first

`selftest.py` runs the real SOCKS5 and HTTP paths against loopback servers, so
the protocol code is exercised on your machine's Python before any credential
or retailer is involved:

```bash
python3 -B selftest.py
```

It needs to bind `127.0.0.1` sockets, so it will not run inside a sandbox that
forbids listening sockets; use a normal shell. On a machine whose Python cannot
write a bytecode cache, keep the `-B`.

---

## Build a list

Sticky-session residential — one session per line, which is what keeps a task
on one IP through checkout:

```bash
python3 build_proxies.py generate \
  --name cyber-residential \
  --host pr.oxylabs.io --ports 7777 \
  --username 'customer-ACCT-cc-us-sessid-{session}-sesstime-30' \
  --password-env OXY_RESI_PASS \
  --count 100
```

Static ISP across a port range:

```bash
python3 build_proxies.py generate \
  --name cyber-isp \
  --host isp.oxylabs.io --ports 8001-8050 \
  --username 'customer-ACCT-cc-us' \
  --password-env OXY_ISP_PASS \
  --count 50
```

`{session}` gets a fresh random ID per line; `{index}` is the line number.
**Confirm the username syntax in your provider dashboard** — the session keyword
and TTL parameter differ between providers, and between an ISP and a
residential product on the same provider. If the template has no `{session}`,
every line shares one session: right for static ISP, wrong for residential, and
the script says so.

Normalize a Webshare download (or any mixed paste) into the four-part format:

```bash
python3 build_proxies.py convert --name stellar-webshare --in webshare-download.txt
```

It accepts `host:port:user:pass`, `user:pass@host:port`, `host:port@user:pass`,
bare `host:port`, a `http://` prefix, and whitespace- or comma-separated
fields. Duplicates are dropped; unparseable lines are reported, redacted.

All three groups at once:

```bash
cp pools.example.json pools.json   # edit, then:
python3 build_proxies.py from-config pools.json
```

Output lands in `out/<name>.proxies.txt`, ready to paste into each bot's
proxies tab.

### HTTP or SOCKS5

The four-part format carries no protocol — the bot decides per proxy group —
so `--scheme socks5` does not change the generated lines. What it does is print
the matching `check_proxies.py` command, so the checker tests the same protocol
the bot will use. Pass it on the provider's SOCKS5 port, not the HTTP one.

For tools that want a proxy URL instead (curl, requests, most libraries):

```bash
python3 build_proxies.py generate ... --scheme socks5 --url-format
# socks5://customer-ACCT-sessid-ab12cd34:PASS@pr.oxylabs.io:7000
```

That form is **not** for bot import. The checker reads it back either way and
picks the protocol up from the prefix.

---

## Check a list

```bash
python3 check_proxies.py out/cyber-isp.proxies.txt \
  --target https://www.therealretailer.com/ \
  --max-latency 2500 --workers 10

# SOCKS5 pool
python3 check_proxies.py out/socks-resi.proxies.txt --scheme socks5 \
  --target https://www.therealretailer.com/
```

`--scheme` sets the protocol for lines with no prefix. A `socks5://` or
`http://` prefix on a line overrides it, so one file can mix both. `socks5h://`
is accepted as a synonym — this client always hands the hostname to the proxy
(remote DNS), since resolving locally leaks the lookup past the proxy and can
reach a different host than the proxy would have.

Writes `alive.txt` (paste-ready) and `dead.txt` (annotated with why) beside the
input.

It separates two failures that look alike but are not:

- **Proxy failure** — `407`, a non-zero SOCKS5 reply code, connection refused,
  timeout, TLS error. The proxy is the problem. Counted dead.
- **Target response** — any HTTP status, `403` included. The proxy carried the
  request and the site answered. Counted alive.

A 403 from a retailer is a *working proxy the site declined*, which is a
different problem from a broken proxy and wants a different fix. Conflating the
two is how good proxies get thrown away.

SOCKS5 failures are reported with the RFC 1928 reply text (`connection not
allowed by ruleset`, `host unreachable`, and so on) instead of a bare failure,
and credential rejection is called out as the SOCKS5 twin of HTTP 407. Pointing
`--scheme socks5` at an HTTP port is diagnosed by name rather than reported as a
timeout, since that mix-up is the most common setup mistake.

The checker forces traffic through the proxy under test: it disables urllib's
`proxy_bypass()`, which reads `NO_PROXY` and, on macOS and Windows, system
network settings. Left enabled, a bypassed request returns a clean `200` while
never touching the proxy at all — a dead proxy scored as healthy.

Test against the retailer you will actually run against, not `example.com`.
Defaults are deliberately gentle (10 concurrent, 15s timeout); residential
pools react badly to a hard sweep.

---

## Notes

- Run the checker from the machine the bots run on. Results from elsewhere say
  nothing about what your bot box can reach.
- Re-check before each drop. Residential pools decay.
- `--seed` makes session IDs reproducible, for comparing two runs.
- SOCKS5 needs no proxy-bypass handling at all: the tunnel is built on a raw
  socket, so there is no library layer that could route a check direct.
