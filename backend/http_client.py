"""Shared HTTP client for every external call.

Rules from the project instructions: a timeout on every call, at most three
attempts with exponential backoff on 429 and 5xx responses (and on network
errors), and one log line per attempt. Secrets (API keys, token= query values) are
masked before anything is logged or put into an error message.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from backend import config

log = logging.getLogger("gridlens.http")
# httpx logs every request URL at INFO; URLs can carry a token, so keep its logger quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_TOKEN_QUERY = re.compile(r"(?i)((?:^|[?&])(?:token|api_?key|access_token)=)[^&#\s]*")


def redact(text: object) -> str:
    """Mask configured secrets and token-like query values in a string."""
    result = _TOKEN_QUERY.sub(r"\1***", str(text))
    for secret in config.SECRET_VALUES:
        result = result.replace(secret, "***")
    return result

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER_SECONDS = 10.0


class ExternalServiceError(Exception):
    """An external service could not be reached after all attempts."""

    def __init__(self, source: str, detail: str, status_code: int | None = None):
        super().__init__(f"{source}: {detail}")
        self.source = source
        self.detail = detail
        self.status_code = status_code


def _new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(config.HTTP_TIMEOUT_SECONDS, connect=config.HTTP_CONNECT_TIMEOUT_SECONDS),
        headers={"User-Agent": config.DEFAULT_USER_AGENT},
        follow_redirects=True,
        transport=transport,
    )


_client: httpx.Client | None = None
_sleep: Callable[[float], None] = time.sleep


def get_client() -> httpx.Client:
    global _client
    if _client is None:
        _client = _new_client()
    return _client


def set_client(client: httpx.Client | None, sleep: Callable[[float], None] | None = None) -> None:
    """Swap the client (and the sleep function) in tests."""
    global _client, _sleep
    _client = client
    _sleep = sleep or time.sleep


def _backoff_seconds(attempt: int, response: httpx.Response | None) -> float:
    if response is not None and response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.replace(".", "", 1).isdigit():
            return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
    return config.HTTP_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))


def request(
    method: str,
    url: str,
    *,
    source: str,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float | None = None,
    throttle: Callable[[], None] | None = None,
) -> httpx.Response:
    """Send a request with retries. Returns the last response; raises only on network failure.

    throttle, when given, is called before every attempt (retries included), e.g. a rate limiter.
    """
    client = get_client()
    response: httpx.Response | None = None
    for attempt in range(1, config.HTTP_MAX_ATTEMPTS + 1):
        if throttle is not None:
            throttle()
        started = time.perf_counter()
        try:
            response = client.request(
                method,
                url,
                params=params,
                headers=headers,
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.TransportError as exc:
            elapsed = time.perf_counter() - started
            log.warning(
                "%s %s %s failed after %.2fs (attempt %d): %s",
                source, method, redact(url), elapsed, attempt, redact(exc),
            )
            if attempt == config.HTTP_MAX_ATTEMPTS:
                raise ExternalServiceError(source, f"network error: {redact(exc)}") from None
            _sleep(_backoff_seconds(attempt, None))
            continue
        except httpx.RequestError as exc:
            # Redirect loops and decoding errors will not improve on retry.
            log.warning("%s %s %s failed: %s", source, method, redact(url), redact(exc))
            raise ExternalServiceError(source, f"request error: {redact(exc)}") from None

        elapsed = time.perf_counter() - started
        cost = response.headers.get("X-RateLimit-Cost")
        log.info(
            "%s %s %s -> %d in %.2fs (attempt %d)%s",
            source,
            method,
            redact(response.request.url),
            response.status_code,
            elapsed,
            attempt,
            f" cost={cost}" if cost else "",
        )
        if response.status_code not in RETRY_STATUS or attempt == config.HTTP_MAX_ATTEMPTS:
            return response
        _sleep(_backoff_seconds(attempt, response))

    assert response is not None  # loop always returns or raises
    return response


def get(url: str, *, source: str, **kwargs: Any) -> httpx.Response:
    return request("GET", url, source=source, **kwargs)


def head(url: str, *, source: str, **kwargs: Any) -> httpx.Response:
    return request("HEAD", url, source=source, **kwargs)
