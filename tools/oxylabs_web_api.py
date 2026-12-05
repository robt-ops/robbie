"""Oxylabs Web API client: live web search and page reading.

Implements the integration described at
https://developers.oxylabs.io/products/web-api/for-agents.md

Two endpoints on https://webapi.oxylabs.io:
    POST /v1/search            ranked results (title, outline, url)
    POST /v1/search/companies  company profiles (answer itself, nothing to scrape)
    POST /v1/scrape            the content of one page

The pattern is search -> scrape. Search locates sources; it does not
substitute for them. Never answer from a search ``outline``: it is
truncated and drops qualifiers.

Authentication is ``Authorization: Bearer $OXYLABS_WEB_API_KEY``. The key is
a spending credential: it is read from the environment at call time and is
never written to source, logs or error messages.

The HTTP layer is injected as ``transport`` so tests exercise retry and
error mapping without touching the network.
"""

from __future__ import annotations

import logging
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urlsplit

API = "https://webapi.oxylabs.io"

#: Statuses worth another attempt. 408 means the scrape timed out server-side
#: and never reached a result; 429 is rate limit *or* spent quota; 5xx is a
#: transient upstream failure. Everything else is a client-side mistake.
RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})

#: A scrape renders a real page. A short timeout fails work that would have
#: succeeded, and the request is still charged.
TIMEOUT_SECONDS = 150.0

MAX_ATTEMPTS = 3
MAX_QUERY_CHARS = 2048
MAX_RESULTS_CAP = 20

#: Below this many characters of visible content, a page is "skeletal": the
#: server returned the shell of something rendered client-side.
SKELETAL_CHARS = 200

#: Two-letter TLDs used as brands rather than countries, so a country-scoped
#: retry against them is meaningless.
BRAND_TLDS = frozenset({
    "io", "ai", "co", "me", "tv", "fm", "ly", "gg", "sh", "to", "cc", "so",
    "am", "is", "it", "us",
})

#: TLDs whose ISO 3166-1 alpha-2 country code differs from the label.
TLD_TO_COUNTRY = {"uk": "GB", "eu": None}

log = logging.getLogger(__name__)


class WebApiError(RuntimeError):
    """Any failure from the Web API or the transport beneath it."""

    def __init__(self, message: str, *, status: int | None = None,
                 title: str | None = None, request_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.title = title
        self.request_id = request_id


class AuthenticationError(WebApiError):
    """401. A credential problem, never a request field. Retrying cannot help."""


class ValidationError(WebApiError):
    """400. Fix the named fields; never resend unchanged."""

    def __init__(self, message: str, *, fields: list[str] | None = None, **kw):
        super().__init__(message, **kw)
        self.fields = fields or []


class RateLimitError(WebApiError):
    """429 that survived full backoff: a quota problem for the account owner."""


class UnreadablePageError(WebApiError):
    """The page stayed empty through every escalation the docs prescribe."""


class MissingKeyError(WebApiError):
    """OXYLABS_WEB_API_KEY is not set. Ask the human; do not invent a key."""


class Response(Protocol):
    """The slice of an HTTP response this client uses."""

    status_code: int

    def json(self) -> Any: ...

    @property
    def text(self) -> str: ...


#: ``(url, payload, headers, timeout) -> Response``. Raise ``TimeoutError`` for
#: a transport timeout and ``ConnectionError`` for a connection that failed or
#: dropped mid-exchange; the client retries both and never lets a library
#: exception escape to the caller.
Transport = Callable[[str, dict, dict, float], Response]

#: Transport failures the client retries. Both mean the request never reached a
#: result, so another attempt is not a duplicate charge.
RETRYABLE_TRANSPORT = (TimeoutError, ConnectionError)


def requests_transport(url: str, payload: dict, headers: dict,
                       timeout: float) -> Response:
    """Default transport. Imported lazily so the module works without requests."""
    import requests

    try:
        return requests.post(url, json=payload, headers=headers, timeout=timeout)
    except requests.Timeout as exc:  # normalise to the stdlib errors
        raise TimeoutError(str(exc)) from exc
    except requests.ConnectionError as exc:
        # Includes proxy errors and a tunnel closed mid-exchange.
        raise ConnectionError(str(exc)) from exc
    except requests.RequestException as exc:
        raise WebApiError(f"transport failed: {type(exc).__name__}") from exc


def _api_key() -> str:
    key = os.environ.get("OXYLABS_WEB_API_KEY", "").strip()
    if not key:
        raise MissingKeyError(
            "OXYLABS_WEB_API_KEY is not set. Ask the user for a Web API key "
            "from dashboard.oxylabs.io; keys for other Oxylabs products 401."
        )
    return key


def _sleep_for(attempt: int) -> float:
    """Exponential backoff with jitter, so concurrent clients do not lockstep."""
    return 2 ** attempt + random.random()


def _problem(resp: Response) -> tuple[str, str, list[str], str | None]:
    """Pull (title, detail, field pointers, request_id) from an RFC 9457 body."""
    try:
        body = resp.json()
    except Exception:
        return "", getattr(resp, "text", "")[:300], [], None
    if not isinstance(body, dict):
        return "", str(body)[:300], [], None
    title = str(body.get("title") or "")
    detail = str(body.get("detail") or "")
    fields = [
        str(e.get("pointer") or "") + ": " + str(e.get("detail") or "")
        for e in body.get("errors") or []
        if isinstance(e, dict)
    ]
    meta = body.get("metadata")
    request_id = str(meta.get("request_id")) if isinstance(meta, dict) and meta.get("request_id") else None
    return title, detail, fields, request_id


@dataclass
class WebApiClient:
    """Calls the Oxylabs Web API, with the retry and error rules the docs set."""

    transport: Transport = requests_transport
    timeout: float = TIMEOUT_SECONDS
    max_attempts: int = MAX_ATTEMPTS
    sleep: Callable[[float], None] = time.sleep
    base_url: str = API
    #: Per-instance scrape cache. A URL is not read twice inside one task.
    _page_cache: dict[tuple, dict] = field(default_factory=dict, repr=False)

    # ---------------------------------------------------------------- transport

    def _post(self, path: str, payload: dict) -> dict:
        headers = {
            "Authorization": f"Bearer {_api_key()}",
            "Content-Type": "application/json",
        }
        last_status: int | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = self.transport(f"{self.base_url}{path}", payload, headers,
                                      self.timeout)
            except RETRYABLE_TRANSPORT as exc:
                if attempt == self.max_attempts:
                    kind = ("timed out" if isinstance(exc, TimeoutError)
                            else "could not connect")
                    raise WebApiError(
                        f"{path} -> {kind} after {self.max_attempts} attempts"
                    ) from exc
                self.sleep(_sleep_for(attempt))
                continue

            status = resp.status_code
            if 200 <= status < 300:  # any 2xx, never a literal 201
                body = resp.json()
                self._log_request_id(path, body)
                return body

            title, detail, fields, request_id = _problem(resp)

            if status == 401:
                raise AuthenticationError(
                    "401 - the Web API key was rejected. Stop and tell the user; "
                    "retrying cannot help.",
                    status=status, title=title, request_id=request_id,
                )
            if status == 400:
                raise ValidationError(
                    f"{path} -> 400 {title or 'VALIDATION_ERROR'}: "
                    f"{detail or 'invalid request'}"
                    + (f" [{'; '.join(fields)}]" if fields else ""),
                    fields=fields, status=status, title=title, request_id=request_id,
                )

            last_status = status
            if status not in RETRYABLE or attempt == self.max_attempts:
                message = f"{path} -> {status}: {title or detail or 'request failed'}"
                if status == 429:
                    raise RateLimitError(
                        message + " (survived full backoff: treat as spent quota, "
                                  "not something to keep retrying)",
                        status=status, title=title, request_id=request_id,
                    )
                raise WebApiError(message, status=status, title=title,
                                  request_id=request_id)
            self.sleep(_sleep_for(attempt))

        raise WebApiError(f"{path} -> gave up after {self.max_attempts} attempts",
                          status=last_status)

    @staticmethod
    def _log_request_id(path: str, body: Any) -> None:
        """Log request_id only, so a failure is reportable. Never the key."""
        meta = body.get("metadata") if isinstance(body, dict) else None
        if isinstance(meta, dict) and meta.get("request_id"):
            log.info("oxylabs %s request_id=%s", path, meta["request_id"])

    # ------------------------------------------------------------------- search

    def search(self, query: str, max_results: int = 10,
               location: str | None = None) -> dict:
        """One question per search. Returns the full envelope, request_id included."""
        payload: dict[str, Any] = {
            "query": _checked_query(query),
            "max_results": _checked_max_results(max_results),
        }
        if location:
            payload["location"] = _checked_location(location)
        return self._post("/v1/search", payload)

    def search_companies(self, query: str, max_results: int = 10) -> dict:
        """Company search returns the data itself. ``location`` is not accepted."""
        return self._post("/v1/search/companies", {
            "query": _checked_query(query),
            "max_results": _checked_max_results(max_results),
        })

    # ------------------------------------------------------------------- scrape

    def scrape(self, url: str, fmt: str = "markdown", location: str | None = None,
               run_js: bool = False, device: str | None = None) -> dict:
        """Read one page. ``markdown`` is a fraction of the tokens of html."""
        payload: dict[str, Any] = {"url": url, "output": [fmt]}
        if location:
            payload["location"] = _checked_location(location)
        if run_js:
            payload["run_js"] = True
        if device:
            payload["device"] = device
        body = self._post("/v1/scrape", payload)
        results = body.get("results") or []
        if not results:
            raise WebApiError(f"/v1/scrape -> no result for {url}",
                              request_id=_request_id(body))
        result = dict(results[0])
        result["request_id"] = _request_id(body)
        return result

    def read_page(self, url: str, location: str | None = None,
                  fmt: str = "markdown") -> dict:
        """Scrape with the escalation the docs prescribe.

        Plain scrape; if the content comes back empty or skeletal, retry once
        with ``run_js``; if it is still empty and the host sits on a country
        TLD, retry once more with ``run_js`` plus that country's ``location``.
        After that the page is unreadable and that is the result to report.
        """
        cache_key = (url, fmt, location)
        if cache_key in self._page_cache:
            return self._page_cache[cache_key]

        attempts: list[str] = []
        result = self.scrape(url, fmt=fmt, location=location)
        attempts.append("plain")

        if _is_skeletal(result.get(fmt)):
            result = self.scrape(url, fmt=fmt, location=location, run_js=True)
            attempts.append("run_js")

            if _is_skeletal(result.get(fmt)):
                country = location or country_for_url(url)
                if country:
                    result = self.scrape(url, fmt=fmt, location=country, run_js=True)
                    attempts.append(f"run_js+location={country}")

                if _is_skeletal(result.get(fmt)):
                    raise UnreadablePageError(
                        f"{url} is unreadable: empty after "
                        f"{', '.join(attempts)}. Report it, do not fill the gap "
                        f"from memory.",
                        request_id=result.get("request_id"),
                    )

        result["attempts"] = attempts
        self._page_cache[cache_key] = result
        return result

    # ----------------------------------------------------------------- research

    def research(self, question: str, read_top: int = 2,
                 location: str | None = None) -> list[dict]:
        """Search, then read the top results, keeping the URL on every fact."""
        envelope = self.search(question, max_results=10, location=location)
        pages: list[dict] = []
        for hit in (envelope.get("results") or [])[:read_top]:
            url = hit.get("url")
            if not url:
                continue
            record = {"url": url, "title": hit.get("title", "")}
            try:
                page = self.read_page(url, location=location)
            except (AuthenticationError, RateLimitError):
                raise  # these stop the whole task, not just this URL
            except WebApiError as exc:
                # A dead URL is a fact to report, not a reason to lose the rest.
                record["error"] = str(exc)
            else:
                record["content"] = page.get("markdown")
                record["request_id"] = page.get("request_id")
                record["attempts"] = page.get("attempts")
            pages.append(record)
        return pages


# ------------------------------------------------------------------- validation

def _checked_query(query: str) -> str:
    text = (query or "").strip()
    if not text:
        raise ValidationError("query must be 1-2048 characters", fields=["#/query"])
    if len(text) > MAX_QUERY_CHARS:
        raise ValidationError(
            f"query is {len(text)} characters; the API caps it at {MAX_QUERY_CHARS}",
            fields=["#/query"],
        )
    return text


def _checked_max_results(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError("max_results must be an integer",
                              fields=["#/max_results"])
    if not 1 <= value <= MAX_RESULTS_CAP:
        raise ValidationError(
            f"max_results must be 1-{MAX_RESULTS_CAP}, got {value}",
            fields=["#/max_results"],
        )
    return value


def _checked_location(location: str) -> str:
    code = (location or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        raise ValidationError(
            f"location must be an ISO 3166-1 alpha-2 country code, got {location!r}",
            fields=["#/location"],
        )
    return code


def _request_id(body: Any) -> str | None:
    meta = body.get("metadata") if isinstance(body, dict) else None
    if isinstance(meta, dict) and meta.get("request_id"):
        return str(meta["request_id"])
    return None


def _is_skeletal(content: Any) -> bool:
    """True when the server returned nothing usable for the page."""
    if content is None:
        return True
    if isinstance(content, (dict, list)):
        return len(content) == 0
    return len(str(content).strip()) < SKELETAL_CHARS


def country_for_url(url: str) -> str | None:
    """The country a URL's TLD implies, or None when it implies nothing.

    ``.lt`` -> ``LT``, ``.co.uk`` -> ``GB``. Brand-use two-letter TLDs such as
    ``.io``, ``.ai``, ``.co`` and ``.me`` carry no country and return None, and
    so do generic TLDs like ``.com``.
    """
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if not host:
        return None
    labels = host.split(".")
    tld = labels[-1]
    if len(tld) != 2 or not tld.isalpha():
        return None
    if tld in BRAND_TLDS:
        return None
    if tld in TLD_TO_COUNTRY:
        return TLD_TO_COUNTRY[tld]
    return tld.upper()


__all__ = [
    "WebApiClient", "WebApiError", "AuthenticationError", "ValidationError",
    "RateLimitError", "UnreadablePageError", "MissingKeyError",
    "country_for_url", "requests_transport", "API", "RETRYABLE",
    "RETRYABLE_TRANSPORT", "TIMEOUT_SECONDS",
]
