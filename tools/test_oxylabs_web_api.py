"""Retry and error-mapping tests for the Oxylabs Web API client.

Every test drives a fake transport, so nothing here touches the network and
nothing here needs a real key. The dummy key below is the only credential the
suite ever sees, so a failing assertion prints that and never a real key.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import oxylabs_web_api as oxy  # noqa: E402

DUMMY_KEY = "test-key-not-a-real-credential"


@pytest.fixture(autouse=True)
def dummy_key(monkeypatch):
    monkeypatch.setenv("OXYLABS_WEB_API_KEY", DUMMY_KEY)


class FakeResponse:
    def __init__(self, status_code: int, body=None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json body")
        return self._body


class FakeTransport:
    """Replays a scripted list of responses and records what it was sent."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append({"url": url, "payload": payload, "headers": headers,
                           "timeout": timeout})
        if not self._responses:
            raise AssertionError("transport called more times than scripted")
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    @property
    def count(self) -> int:
        return len(self.calls)


def client(*responses, **kw):
    """A client whose sleeps are recorded instead of slept."""
    slept: list[float] = []
    transport = FakeTransport(*responses)
    c = oxy.WebApiClient(transport=transport, sleep=slept.append, **kw)
    return c, transport, slept


def ok_search(request_id="rid-search-1", results=None):
    return FakeResponse(200, {
        "state": "done",
        "results": results if results is not None else [
            {"title": "T", "outline": ["o"], "url": "https://example.com/a",
             "metadata": {"position": 1}},
        ],
        "related_questions": [],
        "related_searches": [],
        "params": {},
        "metadata": {"timestamp": 1, "request_id": request_id},
    })


def ok_scrape(markdown="x" * 500, request_id="rid-scrape-1"):
    return FakeResponse(200, {
        "state": "done",
        "results": [{"markdown": markdown,
                     "metadata": {"url": "https://example.com/a"}}],
        "metadata": {"timestamp": 1, "request_id": request_id},
    })


def problem(status, title, detail="boom", errors=None, request_id="rid-err"):
    return FakeResponse(status, {
        "status": status, "title": title, "detail": detail,
        "instance": "abc",
        "metadata": {"timestamp": 1, "request_id": request_id},
        "errors": errors or [],
    })


# --------------------------------------------------------------- happy path

def test_search_sends_bearer_header_and_timeout():
    c, t, _ = client(ok_search())
    c.search("one question per search", max_results=5)
    call = t.calls[0]
    assert call["url"] == "https://webapi.oxylabs.io/v1/search"
    assert call["headers"]["Authorization"] == f"Bearer {DUMMY_KEY}"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["timeout"] == pytest.approx(150.0)
    assert call["payload"] == {"query": "one question per search",
                               "max_results": 5}


def test_success_is_any_2xx_not_a_literal_200():
    body = {"state": "done", "results": [], "metadata": {"request_id": "r"}}
    c, _, _ = client(FakeResponse(202, body))
    assert c.search("accepted counts as success")["state"] == "done"


def test_scrape_defaults_to_markdown_and_returns_request_id():
    c, t, _ = client(ok_scrape(request_id="rid-42"))
    result = c.scrape("https://example.com/a")
    assert t.calls[0]["payload"] == {"url": "https://example.com/a",
                                    "output": ["markdown"]}
    assert result["request_id"] == "rid-42"


def test_company_search_never_sends_location():
    c, t, _ = client(ok_search())
    c.search_companies("proxy providers in lithuania", max_results=3)
    assert t.calls[0]["url"].endswith("/v1/search/companies")
    assert "location" not in t.calls[0]["payload"]


def test_location_is_normalised_to_alpha_2():
    c, t, _ = client(ok_search())
    c.search("prices", location="de")
    assert t.calls[0]["payload"]["location"] == "DE"


# ------------------------------------------------------------ error mapping

def test_401_raises_authentication_error_and_is_not_retried():
    c, t, slept = client(problem(401, "UNAUTHORIZED", "key rejected"))
    with pytest.raises(oxy.AuthenticationError) as exc:
        c.search("anything")
    assert t.count == 1, "401 must never be retried"
    assert slept == []
    assert exc.value.status == 401
    assert DUMMY_KEY not in str(exc.value)


def test_400_raises_validation_error_naming_the_field_and_is_not_retried():
    resp = problem(400, "VALIDATION_ERROR", "1 request field is invalid",
                   errors=[{"pointer": "#/max_results",
                            "detail": "Input should be less than or equal to 20"}])
    c, t, slept = client(resp)
    with pytest.raises(oxy.ValidationError) as exc:
        c.search("anything")
    assert t.count == 1, "400 must never be resent unchanged"
    assert slept == []
    assert "#/max_results" in str(exc.value)
    assert exc.value.fields == [
        "#/max_results: Input should be less than or equal to 20"]


def test_404_is_not_retryable():
    c, t, _ = client(problem(404, "NOT_FOUND"))
    with pytest.raises(oxy.WebApiError) as exc:
        c.search("anything")
    assert t.count == 1
    assert not isinstance(exc.value, (oxy.AuthenticationError,
                                      oxy.ValidationError))
    assert exc.value.status == 404


def test_error_without_json_body_falls_back_to_text():
    c, _, _ = client(FakeResponse(418, None, text="teapot prose"))
    with pytest.raises(oxy.WebApiError) as exc:
        c.search("anything")
    assert "teapot prose" in str(exc.value) or "418" in str(exc.value)


def test_errors_carry_the_request_id_so_failures_are_reportable():
    c, _, _ = client(problem(500, "INTERNAL", request_id="rid-boom"),
                     problem(500, "INTERNAL", request_id="rid-boom"),
                     problem(500, "INTERNAL", request_id="rid-boom"))
    with pytest.raises(oxy.WebApiError) as exc:
        c.search("anything")
    assert exc.value.request_id == "rid-boom"


# -------------------------------------------------------------------- retry

@pytest.mark.parametrize("status", sorted(oxy.RETRYABLE))
def test_retryable_status_then_success(status):
    c, t, slept = client(problem(status, "TRANSIENT"), ok_search())
    assert c.search("anything")["state"] == "done"
    assert t.count == 2
    assert len(slept) == 1 and slept[0] > 0, "backoff must be waited, with jitter"


def test_retries_stop_at_three_attempts():
    c, t, slept = client(problem(503, "UPSTREAM"), problem(503, "UPSTREAM"),
                         problem(503, "UPSTREAM"))
    with pytest.raises(oxy.WebApiError):
        c.search("anything")
    assert t.count == 3, "max ~3 attempts"
    assert len(slept) == 2


def test_backoff_is_exponential_with_jitter():
    c, _, slept = client(problem(500, "X"), problem(500, "X"), ok_search())
    c.search("anything")
    assert 2 <= slept[0] < 3 and 4 <= slept[1] < 5
    assert slept[0] != int(slept[0]), "jitter must not be a whole number"


def test_429_surviving_backoff_becomes_a_quota_error():
    c, t, _ = client(problem(429, "TOO_MANY_REQUESTS", "quota or rate limit"),
                     problem(429, "TOO_MANY_REQUESTS", "quota or rate limit"),
                     problem(429, "TOO_MANY_REQUESTS", "quota or rate limit"))
    with pytest.raises(oxy.RateLimitError) as exc:
        c.search("anything")
    assert t.count == 3
    assert exc.value.status == 429


def test_search_faulted_500_is_retried_then_surfaced():
    faulted = FakeResponse(500, {
        "status": 500, "state": "faulted",
        "title": "REQUEST_FAILED_AFTER_MANY_RETRIES",
        "detail": "every search engine failed",
        "metadata": {"request_id": "rid-faulted"},
    })
    c, t, _ = client(faulted, faulted, ok_search())
    assert c.search("anything")["state"] == "done"
    assert t.count == 3


def test_transport_timeout_is_retried_then_surfaced():
    c, t, slept = client(TimeoutError("read timeout"), TimeoutError("read timeout"),
                         TimeoutError("read timeout"))
    with pytest.raises(oxy.WebApiError) as exc:
        c.search("anything")
    assert t.count == 3
    assert len(slept) == 2
    assert "timed out" in str(exc.value)


def test_transport_timeout_then_success():
    c, t, _ = client(TimeoutError("read timeout"), ok_search())
    assert c.search("anything")["state"] == "done"
    assert t.count == 2


# ------------------------------------------------- client-side field guards

def test_max_results_above_20_is_rejected_without_a_call():
    c, t, _ = client()
    with pytest.raises(oxy.ValidationError) as exc:
        c.search("anything", max_results=21)
    assert t.count == 0
    assert "#/max_results" in exc.value.fields


def test_query_over_2048_chars_is_rejected_without_a_call():
    c, t, _ = client()
    with pytest.raises(oxy.ValidationError):
        c.search("q" * 2049)
    assert t.count == 0


def test_empty_query_is_rejected():
    c, _, _ = client()
    with pytest.raises(oxy.ValidationError):
        c.search("   ")


def test_bad_location_is_rejected_without_a_call():
    c, t, _ = client()
    with pytest.raises(oxy.ValidationError):
        c.search("anything", location="Germany")
    assert t.count == 0


def test_missing_key_raises_before_any_request(monkeypatch):
    monkeypatch.delenv("OXYLABS_WEB_API_KEY", raising=False)
    c, t, _ = client(ok_search())
    with pytest.raises(oxy.MissingKeyError):
        c.search("anything")
    assert t.count == 0


# ----------------------------------------------- empty / skeletal escalation

def test_skeletal_page_is_retried_once_with_run_js():
    c, t, _ = client(ok_scrape(markdown=""), ok_scrape(markdown="y" * 400))
    result = c.read_page("https://example.com/app")
    assert t.count == 2
    assert "run_js" not in t.calls[0]["payload"]
    assert t.calls[1]["payload"]["run_js"] is True
    assert result["attempts"] == ["plain", "run_js"]


def test_run_js_is_never_sent_by_default():
    c, t, _ = client(ok_scrape(markdown="z" * 400))
    c.read_page("https://example.com/a")
    assert t.count == 1
    assert "run_js" not in t.calls[0]["payload"]


def test_country_tld_gets_a_third_attempt_with_location():
    c, t, _ = client(ok_scrape(markdown=""), ok_scrape(markdown=""),
                     ok_scrape(markdown="w" * 400))
    result = c.read_page("https://example.lt/page")
    assert t.count == 3
    assert t.calls[2]["payload"]["run_js"] is True
    assert t.calls[2]["payload"]["location"] == "LT"
    assert result["attempts"] == ["plain", "run_js", "run_js+location=LT"]


def test_co_uk_maps_to_gb():
    c, t, _ = client(ok_scrape(markdown=""), ok_scrape(markdown=""),
                     ok_scrape(markdown="v" * 400))
    c.read_page("https://example.co.uk/page")
    assert t.calls[2]["payload"]["location"] == "GB"


def test_brand_tld_gets_no_third_attempt_and_is_reported_unreadable():
    c, t, _ = client(ok_scrape(markdown=""), ok_scrape(markdown=""))
    with pytest.raises(oxy.UnreadablePageError) as exc:
        c.read_page("https://example.io/page")
    assert t.count == 2, ".io is brand use, so a country retry is meaningless"
    assert "unreadable" in str(exc.value)


def test_still_empty_after_three_attempts_is_unreadable():
    c, t, _ = client(ok_scrape(markdown=""), ok_scrape(markdown=""),
                     ok_scrape(markdown=""))
    with pytest.raises(oxy.UnreadablePageError):
        c.read_page("https://example.es/page")
    assert t.count == 3


@pytest.mark.parametrize("url,expected", [
    ("https://example.lt/x", "LT"),
    ("https://example.es/x", "ES"),
    ("https://example.co.uk/x", "GB"),
    ("https://example.de/x", "DE"),
    ("https://example.com/x", None),
    ("https://example.io/x", None),
    ("https://example.ai/x", None),
    ("https://example.co/x", None),
    ("https://example.me/x", None),
    ("https://example.eu/x", None),
    ("not a url", None),
])
def test_country_for_url(url, expected):
    assert oxy.country_for_url(url) == expected


# ----------------------------------------------------------------- research

def test_research_keeps_other_sources_when_one_url_dies():
    search = ok_search(results=[
        {"title": "A", "url": "https://example.com/a", "metadata": {"position": 1}},
        {"title": "B", "url": "https://example.com/b", "metadata": {"position": 2}},
    ])
    c, _, _ = client(search,
                     problem(404, "NOT_FOUND"),          # /a dies
                     ok_scrape(markdown="b" * 400))      # /b reads fine
    pages = c.research("a question", read_top=2)
    assert [p["url"] for p in pages] == ["https://example.com/a",
                                         "https://example.com/b"]
    assert "error" in pages[0] and "content" in pages[1]


def test_research_propagates_authentication_error():
    c, _, _ = client(ok_search(), problem(401, "UNAUTHORIZED"))
    with pytest.raises(oxy.AuthenticationError):
        c.research("a question", read_top=1)


def test_a_url_is_not_scraped_twice_in_one_task():
    c, t, _ = client(ok_scrape(markdown="c" * 400))
    first = c.read_page("https://example.com/same")
    second = c.read_page("https://example.com/same")
    assert t.count == 1, "cache by URL"
    assert first is second


# -------------------------------------------------------------------- hygiene

def test_the_key_is_never_logged(caplog):
    import logging as _logging
    caplog.set_level(_logging.DEBUG)
    c, _, _ = client(ok_search(request_id="rid-logged"))
    c.search("anything")
    assert "rid-logged" in caplog.text, "request_id must be logged"
    assert DUMMY_KEY not in caplog.text, "the key must never reach the log"


def test_the_key_is_read_at_call_time_not_import_time(monkeypatch):
    monkeypatch.setenv("OXYLABS_WEB_API_KEY", "rotated-key-value")
    c, t, _ = client(ok_search())
    c.search("anything")
    assert t.calls[0]["headers"]["Authorization"] == "Bearer rotated-key-value"


def test_connection_error_is_retried_then_surfaced_as_webapierror():
    c, t, slept = client(ConnectionError("tunnel closed mid-exchange"),
                         ConnectionError("tunnel closed mid-exchange"),
                         ConnectionError("tunnel closed mid-exchange"))
    with pytest.raises(oxy.WebApiError) as exc:
        c.search("anything")
    assert t.count == 3
    assert len(slept) == 2
    assert "could not connect" in str(exc.value)


def test_connection_error_then_success():
    c, t, _ = client(ConnectionError("proxy reset"), ok_search())
    assert c.search("anything")["state"] == "done"
    assert t.count == 2


def test_no_requests_exception_escapes_the_client(monkeypatch):
    """A library exception must never reach the caller unwrapped."""
    import requests

    def exploding_post(url, json, headers, timeout):
        raise requests.exceptions.ProxyError("Unable to connect to proxy")

    monkeypatch.setattr(requests, "post", exploding_post)
    c = oxy.WebApiClient(transport=oxy.requests_transport, sleep=lambda _: None)
    with pytest.raises(oxy.WebApiError):
        c.search("anything")


def test_unexpected_requests_exception_becomes_webapierror(monkeypatch):
    import requests

    def exploding_post(url, json, headers, timeout):
        raise requests.exceptions.TooManyRedirects("loop")

    monkeypatch.setattr(requests, "post", exploding_post)
    with pytest.raises(oxy.WebApiError) as exc:
        oxy.requests_transport("https://x", {}, {}, 1.0)
    assert "TooManyRedirects" in str(exc.value)
