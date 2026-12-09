import ssl

import httpx
import pytest
import respx

from bolo.sources.http import (
    EXTRA_CA_DIR,
    FetchError,
    PoliteClient,
    SourceBlockedError,
    parse_xml,
    ssl_context,
)

URL = "https://example.test/x"


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(ft: FakeTime, **kw) -> PoliteClient:
    return PoliteClient(sleep=ft.sleep, clock=ft.clock, backoff_base_s=2.0, **kw)


@respx.mock
def test_rate_limit_spaces_requests() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"<a/>"))
    ft = FakeTime()
    with make(ft, max_requests_per_second=1.0) as c:
        c.get_bytes(URL)
        ft.now += 0.25
        c.get_bytes(URL)
    assert ft.sleeps == [pytest.approx(0.75)]


@respx.mock
def test_retries_5xx_with_exponential_backoff() -> None:
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(503), httpx.Response(502), httpx.Response(200, content=b"ok")]
    )
    ft = FakeTime()
    with make(ft, max_requests_per_second=1000) as c:
        assert c.get_bytes(URL) == b"ok"
    assert route.call_count == 3
    backoffs = [s for s in ft.sleeps if s >= 1]
    assert backoffs == [2.0, 4.0]


@respx.mock
def test_gives_up_after_max_retries() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(500))
    with make(FakeTime(), max_retries=2) as c, pytest.raises(FetchError):
        c.get_bytes(URL)
    assert route.call_count == 3


@respx.mock
def test_4xx_is_not_retried() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(404))
    with make(FakeTime()) as c, pytest.raises(httpx.HTTPStatusError):
        c.get_bytes(URL)
    assert route.call_count == 1


@respx.mock
def test_tls_handshake_refusal_reports_blocked_network() -> None:
    respx.get(URL).mock(side_effect=httpx.ConnectError("[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE]"))
    with make(FakeTime()) as c, pytest.raises(SourceBlockedError, match="home connection"):
        c.get_bytes(URL)


@respx.mock
def test_certificate_failure_is_not_reported_as_blocked() -> None:
    respx.get(URL).mock(side_effect=httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] nope"))
    with make(FakeTime()) as c, pytest.raises(FetchError, match="certificate"):
        c.get_bytes(URL)


@respx.mock
def test_sends_user_agent() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=b""))
    with make(FakeTime()) as c:
        c.get_bytes(URL)
    assert route.calls.last.request.headers["User-Agent"].startswith("bolo/")


def test_ssl_context_verifies_and_includes_bundled_intermediate() -> None:
    ctx = ssl_context()
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    assert list(EXTRA_CA_DIR.glob("*.pem"))
    subjects = [dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()]
    assert "Sectigo Public Server Authentication CA DV R36" in subjects


def test_parse_xml_strips_namespaces() -> None:
    root = parse_xml(b'<A xmlns="urn:x" xmlns:i="urn:i"><B i:nil="true">1</B></A>')
    assert root.tag == "A"
    b = root.find("B")
    assert b is not None and b.text == "1" and b.get("nil") == "true"
