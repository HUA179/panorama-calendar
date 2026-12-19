"""Shared HTTP client helpers with bounded retries and redirect host guards."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from types import TracebackType
from typing import Self

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9",
}
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_DELAY = 5.0


def _retry_delay(
    attempt: int,
    base_delay: float,
    retry_after: str | None = None,
) -> float:
    """Compute a bounded retry delay, honoring numeric Retry-After headers."""
    if retry_after is not None:
        try:
            parsed = float(retry_after.strip())
        except ValueError:
            parsed = -1.0
        if parsed >= 0:
            return min(parsed, _MAX_RETRY_DELAY)
    jitter = random.uniform(0.0, base_delay * 0.25)
    return min(base_delay * (2 ** (attempt - 1)) + jitter, _MAX_RETRY_DELAY)


def get_with_retry(
    client: httpx.Client,
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    max_attempts: int = 3,
    base_delay: float = 0.25,
    sleep: Callable[[float], None] = time.sleep,
) -> httpx.Response:
    """Perform a GET request with bounded retries and final-host enforcement.

    Args:
        client: Configured ``httpx.Client`` instance.
        url: Target URL to retrieve.
        allowed_hosts: Optional allowlist enforced on the final HTTPS response URL
            after redirects.
        max_attempts: Total attempts including the initial request.
        base_delay: Base exponential backoff delay in seconds.
        sleep: Delay function, injectable in tests.

    Returns:
        The successful ``httpx.Response``.

    Raises:
        ValueError: If ``max_attempts`` is less than 1.
        httpx.HTTPError: If all retries fail, a redirect leaves ``allowed_hosts``,
            or the server responds with a non-retryable error status.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    for attempt in range(1, max_attempts + 1):
        try:
            response = client.get(url)
        except httpx.TransportError as error:
            if attempt >= max_attempts:
                raise
            delay = _retry_delay(attempt, base_delay)
            logger.warning(
                "HTTP transport error for %s (attempt %d/%d): %s; retrying in %.2fs",
                url,
                attempt,
                max_attempts,
                error,
                delay,
            )
            sleep(delay)
            continue

        if allowed_hosts is not None and (
            response.url.scheme != "https" or response.url.host not in allowed_hosts
        ):
            response.close()
            raise httpx.RequestError(
                f"redirected to disallowed host: {response.url.host}",
                request=response.request,
            )

        if response.status_code in RETRYABLE_STATUS_CODES and attempt < max_attempts:
            delay = _retry_delay(attempt, base_delay, response.headers.get("Retry-After"))
            logger.warning(
                "HTTP %d for %s (attempt %d/%d); retrying in %.2fs",
                response.status_code,
                url,
                attempt,
                max_attempts,
                delay,
            )
            response.close()
            sleep(delay)
            continue

        response.raise_for_status()
        return response

    raise AssertionError("unreachable")


class ManagedHttpClient:
    """Base wrapper that only closes HTTP clients created by itself."""

    def __init__(self, client: httpx.Client | None = None, timeout: float = 20.0) -> None:
        """Reuse an injected client without taking ownership, or build a default one."""
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
        )

    def close(self) -> None:
        """Close the underlying client only when this wrapper created it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        """Allow deterministic cleanup with a ``with`` block."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release resources when leaving a ``with`` block."""
        self.close()
