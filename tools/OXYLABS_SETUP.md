# Oxylabs Web API — setup status and constraints (handoff)

Last verified: 2026-12-20. Written by a Claude Code cloud session for robt-ops/robbie.

## Endpoints and auth

- REST: `POST https://webapi.oxylabs.io/v1/search`, `/v1/search/companies`, `/v1/scrape`
- Remote MCP: `https://mcp.oxylabs.io/web-api-mcp`  (NOT `/mcp` — that path is the
  self-hosted server's local endpoint, `http://<host>:8080/mcp`)
- Auth on both: `Authorization: Bearer <Web API key>`. There is no OAuth lane.
- The key comes from a **Web API product instance** page in the Oxylabs dashboard,
  copied from the top of that instance. Credentials for other Oxylabs products 401 here.

## Where it works

| Surface | Status |
| --- | --- |
| Claude Code on the Mac | Works, via plugin `oxylabs-web-api@oxylabs-web-api` |
| Claude Code cloud sessions | Works, both hosts, key injected by the agent proxy |
| Codex CLI | Works — the CLI can send custom headers |
| ChatGPT web | **Cannot work with the hosted server.** See below. |

## ChatGPT web is structurally blocked

OpenAI's authentication docs state ChatGPT "does **not** support machine-to-machine
OAuth grants such as client credentials, service accounts, or JWT bearer assertions,
nor can it present custom API keys or customer-provided mTLS certificates."

ChatGPT only performs OAuth 2.1, obtaining the token itself. The Oxylabs hosted server
authenticates solely by a static Bearer key. The requirements do not intersect.
Oxylabs documents the same wall from its side: OAuth-only remote clients "can't send
custom headers and can't connect to the Remote MCP server."

This is not a configuration error and cannot be fixed by re-entering the key.

Only route, if ChatGPT web access is required:
1. Confirm the plan allows it at all. Custom MCP is Business/Enterprise/Edu; Pro can
   connect custom MCP servers with read/fetch permissions. Plus cannot.
2. Run the self-hosted server (`oxylabs-web-api-mcp`) over **stdio** under OpenAI's
   `tunnel-client` (Secure MCP Tunnel). stdio means no listening port, which avoids
   the self-hosted HTTP server's lack of authentication — Oxylabs warns that anyone
   who can reach that HTTP server can spend the key in its environment.
3. Needs a Platform organization, a runtime API key, and Tunnels Read + Use.
   `tunnel-client` must stay running. Tunnels do not support plugin publishing.

## Two traps that cost ~2 weeks here

1. **"Connected" proves nothing.** `claude mcp list` showing `Connected`, and ChatGPT's
   tool-discovery scan, both succeed with an invalid or absent key. The key is checked
   only when a tool runs. Oxylabs' own docs say this. Verify with a real search.
2. **A 401 has exactly one documented cause: an invalid key.** Not a tier, not a separate
   MCP entitlement. Two weeks were lost to assuming otherwise; the stored value was simply
   wrong. Oxylabs' troubleshooting table maps 401 → "The Web API key is invalid."

## Key handling

- The key lives in the macOS Keychain under service name `oxylabs`.
  Read it with `security find-generic-password -s oxylabs -w`.
- No plaintext key in `.zshrc`, in any `.env`, or in any repo.
- Do not ask for the key in chat and do not echo it. An earlier key was pasted into a
  transcript and had to be rotated.
- The self-hosted server reads `OXYLABS_WEB_API_KEY` from its environment; real
  environment variables take precedence over any `.env`.

## Repo client

`tools/oxylabs_web_api.py` on branch `claude/elegant-hypatia-o03tux` (draft pull request robt-ops/robbie#10)
calls the REST API directly, with a dependency-injected transport and 53 passing tests.
Nothing in the project calls it at runtime yet. Notes:

- Real `/v1/scrape` params: `url`, `output`, `json`, `location`, `device`, `run_js`.
  Web Scraper API params (`source`, `geo_location`, `render`, `parse`, `markdown`)
  are rejected with `UNSUPPORTED_BODY_PROPERTY`.
- Branch on `title` in RFC 9457 problem bodies, never on `detail`.
- Retry transport timeouts and 408/429/5xx only; never retry 400 or 401.
- Oxylabs refuses some domains outright: `direct.playstation.com` returns
  `400 INVALID_BODY_PROPERTY [#/url: Value not supported]`. No key fixes that.
- Remote MCP truncates long pages because it runs over HTTP. Use `json_prompt`, or
  the REST API, or self-host over stdio for large pages.
