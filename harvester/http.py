from __future__ import annotations

import logging
import time
from typing import Any, Callable

import httpx

log = logging.getLogger(__name__)

USER_AGENT = "job-harvester-2027/1.0 (+https://github.com; personal job tracker)"


class FetchError(RuntimeError):
    pass


def make_client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=timeout,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
    )


def request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retries: int = 2,
    backoff: float = 1.5,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> httpx.Response:
    """HTTP request with retry on transport errors / 429 / 5xx. Raises FetchError."""
    last = ""
    for attempt in range(retries + 1):
        try:
            resp = client.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            last = f"{type(exc).__name__}: {exc}"
        except httpx.HTTPError as exc:  # TooManyRedirects, DecodingError, ...: not retryable
            raise FetchError(f"{method} {url} -> {type(exc).__name__}: {exc}") from exc
        else:
            if resp.status_code < 400:
                return resp
            last = f"HTTP {resp.status_code}"
            if resp.status_code != 429 and resp.status_code < 500:
                raise FetchError(f"{method} {url} -> {last}")
            retry_after = resp.headers.get("retry-after", "")
            if retry_after.isdigit():
                sleep(min(int(retry_after), 30))
                continue
        if attempt < retries:
            sleep(backoff * (2**attempt))
    raise FetchError(f"{method} {url} failed after {retries + 1} attempts: {last}")


def get_json(client: httpx.Client, url: str, **kwargs: Any) -> Any:
    resp = request(client, "GET", url, **kwargs)
    try:
        return resp.json()
    except ValueError as exc:
        raise FetchError(f"GET {url}: response is not JSON") from exc


def post_json(client: httpx.Client, url: str, body: Any, **kwargs: Any) -> Any:
    resp = request(client, "POST", url, json=body, **kwargs)
    try:
        return resp.json()
    except ValueError as exc:
        raise FetchError(f"POST {url}: response is not JSON") from exc


def get_text(client: httpx.Client, url: str, **kwargs: Any) -> str:
    return request(client, "GET", url, **kwargs).text
