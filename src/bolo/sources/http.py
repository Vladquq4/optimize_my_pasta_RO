"""Polite HTTP fetching for the Monitorul Prețurilor XML service.

At most `max_requests_per_second`, a descriptive User-Agent, a timeout, and
retries with exponential backoff on network errors, 429 and 5xx.
"""

from __future__ import annotations

import logging
import ssl
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from xml.etree import ElementTree as ET

import certifi
import httpx

log = logging.getLogger(__name__)

USER_AGENT = "bolo/0.1 (university project; shopping-trip optimizer; low volume)"
RETRY_STATUS = {429, 500, 502, 503, 504}
EXTRA_CA_DIR = Path(__file__).parent / "certs"


def ssl_context() -> ssl.SSLContext:
    """certifi's roots plus the intermediates that misconfigured servers fail to send.

    monitorulpreturilor.info serves the wrong intermediate certificate. Windows
    fetches the right one on its own, OpenSSL (Python, Linux, Raspberry Pi)
    does not. Verification stays fully on.
    """
    ctx = ssl.create_default_context(cafile=certifi.where())
    for pem in sorted(EXTRA_CA_DIR.glob("*.pem")):
        ctx.load_verify_locations(cafile=str(pem))
    return ctx


class SourceBlockedError(RuntimeError):
    """The server refused the TLS handshake or connection, as it does for datacenter IPs."""


class FetchError(RuntimeError):
    """The request kept failing after every retry."""


class PoliteClient:
    """An httpx client with rate limiting and retries. Use as a context manager."""

    def __init__(
        self,
        *,
        max_requests_per_second: float = 1.0,
        timeout_s: float = 30.0,
        max_retries: int = 4,
        backoff_base_s: float = 2.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval = 1.0 / max_requests_per_second
        self._max_retries = max_retries
        self._backoff_base = backoff_base_s
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self._client = httpx.Client(
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/xml, text/xml"},
            transport=transport,
            verify=ssl_context(),
            follow_redirects=True,
        )

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _wait_turn(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def get_bytes(self, url: str, params: Mapping[str, str | int | float] | None = None) -> bytes:
        """GET a URL and return the raw body, retrying transient failures."""
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            if attempt:
                delay = self._backoff_base * 2 ** (attempt - 1)
                log.warning("retry %d/%d for %s in %.0fs", attempt, self._max_retries, url, delay)
                self._sleep(delay)
            self._wait_turn()
            try:
                response = self._client.get(url, params=params)
            except httpx.ConnectError as exc:
                if "certificate_verify_failed" in str(exc).lower():
                    raise FetchError(
                        f"{url}: TLS certificate did not verify. The server may have changed "
                        f"its certificate chain; check the intermediates in {EXTRA_CA_DIR}."
                    ) from exc
                if _looks_blocked(exc):
                    raise SourceBlockedError(
                        f"{url}: TLS handshake refused. The service blocks datacenter, cloud "
                        "and VPN IPs; run this from a home connection."
                    ) from exc
                last_error = exc
                continue
            except httpx.TransportError as exc:  # timeouts, resets
                last_error = exc
                continue
            if response.status_code in RETRY_STATUS:
                last_error = httpx.HTTPStatusError(
                    f"HTTP {response.status_code}", request=response.request, response=response
                )
                continue
            response.raise_for_status()
            return response.content
        raise FetchError(f"{url} failed after {self._max_retries + 1} attempts") from last_error

    def get_xml(
        self, url: str, params: Mapping[str, str | int | float] | None = None
    ) -> ET.Element:
        return parse_xml(self.get_bytes(url, params))


def _looks_blocked(exc: httpx.ConnectError) -> bool:
    text = str(exc).lower()
    return any(s in text for s in ("handshake", "ssl", "tls", "eof occurred"))


def parse_xml(body: bytes) -> ET.Element:
    """Parse XML and strip namespaces, so callers can use plain tag names."""
    root = ET.fromstring(body)
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
        for key in list(el.attrib):
            if "}" in key:
                el.attrib[key.split("}", 1)[1]] = el.attrib.pop(key)
    return root
