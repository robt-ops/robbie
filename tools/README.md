# tools/

## `oxylabs_web_api.py` — Oxylabs Web API client

Live web search and page reading, per
<https://developers.oxylabs.io/products/web-api/for-agents.md>.

**Nothing in this repo calls it yet.** The THOR strategies are Pine Script and
`backtest.py` reads a local OHLCV CSV, so the project makes no outbound HTTP
calls. This module is here for when something needs live data (pulling
TradingView docs, symbol pages, news around a backtest window) and as the
tested reference for the retry and error rules.

### Key

The key is read from `OXYLABS_WEB_API_KEY` at call time, never hardcoded and
never logged. Get one from a **Web API** product instance at
<https://dashboard.oxylabs.io/> — keys for other Oxylabs products return 401.

```bash
export OXYLABS_WEB_API_KEY=...   # never commit this
```

Do not put the key in a tracked file. `.env` is gitignored.

### Use

```python
from oxylabs_web_api import WebApiClient

c = WebApiClient()

# search to find, scrape to read — never answer from a search `outline`
env = c.search("pine script atr trailing stop", max_results=5, location="US")
page = c.read_page(env["results"][0]["url"])
print(page["markdown"])

# or both at once, with the URL kept on every source
for src in c.research("how strategy.exit trail_points works", read_top=2):
    ...
```

`read_page` applies the documented escalation: plain scrape, then once with
`run_js: true` if the page is empty or skeletal, then once more with `run_js`
plus the country `location` if the host sits on a country TLD (`.lt` → `LT`,
`.co.uk` → `GB`; brand TLDs like `.io` and `.ai` are skipped). After that it
raises `UnreadablePageError` — report that, never fill the gap from memory.

### Errors

| Raised | When |
|---|---|
| `MissingKeyError` | `OXYLABS_WEB_API_KEY` unset — ask a human, don't invent one |
| `AuthenticationError` | 401. Stop; retrying cannot help |
| `ValidationError` | 400, with the offending `errors[].pointer`. Never resent unchanged |
| `RateLimitError` | 429 that survived full backoff — a quota problem |
| `UnreadablePageError` | empty through every escalation |
| `WebApiError` | anything else, including transport failures |

Retries: transport timeouts, connection drops, and `408`/`429`/`5xx` only — 3
attempts, exponential backoff with jitter. Client timeout is 150 s because a
scrape renders a real page.

### Tests

```bash
python3 -m pytest tools/test_oxylabs_web_api.py -q
```

53 tests, all against a scripted fake transport — no network, no real key.

## See also

[`OXYLABS_SETUP.md`](OXYLABS_SETUP.md) — which Oxylabs surfaces are configured
and verified, the endpoint and auth model, why ChatGPT web cannot connect to the
hosted MCP server, and the two diagnostic traps that make a bad key look like
something else.
