"""Thin PagerDuty REST API client.

Everything HTTP-specific lives here, so the tool logic in `tools.py` only deals
with Python dicts:

- auth + API version headers
- offset pagination (`limit` / `offset` / `more`)
- retries: HTTP 429 (honouring `ratelimit-reset` / `Retry-After`), 5xx and
  network errors, with a capped backoff
- HTTP errors mapped to `PagerDutyError` with a message a human (or an LLM)
  can act on
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.pagerduty.com"
PAGE_SIZE = 100  # PagerDuty's maximum `limit` for classic offset pagination
MAX_BACKOFF_SECONDS = 30.0


class PagerDutyError(Exception):
    """A PagerDuty request failed in a way the caller should report, not crash on."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class NotFoundError(PagerDutyError):
    """The requested PagerDuty object does not exist (HTTP 404)."""


class PagerDutyClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._http = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Token token={token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
            },
        )
        self._max_retries = max_retries
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ core

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a path and return the decoded JSON body, retrying transient failures."""
        attempt = 0
        while True:
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise PagerDutyError(f"Could not reach PagerDuty ({exc.__class__.__name__}): {exc}") from exc
                self._backoff(attempt, None)
                attempt += 1
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= self._max_retries:
                    raise self._error_for(resp)
                self._backoff(attempt, resp)
                attempt += 1
                continue

            if resp.status_code >= 400:
                raise self._error_for(resp)
            return resp.json()

    def paginate(
        self,
        path: str,
        key: str,
        params: dict[str, Any] | None = None,
        *,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """Collect `body[key]` across pages until `more` is false or `max_items` is reached."""
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            page_size = PAGE_SIZE if max_items is None else max(1, min(PAGE_SIZE, max_items - len(items)))
            body = self.get(path, {**(params or {}), "limit": page_size, "offset": offset})
            page = body.get(key, [])
            items.extend(page)
            if max_items is not None and len(items) >= max_items:
                return items[:max_items]
            if not body.get("more") or not page:
                return items
            offset += len(page)

    # --------------------------------------------------------------- helpers

    def _backoff(self, attempt: int, resp: httpx.Response | None) -> None:
        delay = None
        if resp is not None:
            # PagerDuty sends `ratelimit-reset` (seconds until the window resets);
            # fall back to the standard `Retry-After` header.
            for header in ("ratelimit-reset", "retry-after"):
                value = resp.headers.get(header)
                if value:
                    try:
                        delay = float(value)
                        break
                    except ValueError:
                        pass
        if delay is None:
            delay = 2.0**attempt  # 1s, 2s, 4s ...
        delay = min(delay, MAX_BACKOFF_SECONDS)
        status = resp.status_code if resp is not None else "network error"
        log.warning("PagerDuty request failed (%s); retrying in %.1fs", status, delay)
        self._sleep(delay)

    @staticmethod
    def _error_for(resp: httpx.Response) -> PagerDutyError:
        detail = ""
        try:
            err = resp.json().get("error", {})
            detail = err.get("message", "")
            if err.get("errors"):
                detail += ": " + "; ".join(err["errors"])
        except ValueError:
            detail = resp.text[:200]

        code = resp.status_code
        path = resp.request.url.path
        if code == 401:
            msg = "PagerDuty rejected the API token (401). Check PAGERDUTY_API_TOKEN."
        elif code == 403:
            msg = f"The API token is not allowed to read {path} (403)."
        elif code == 404:
            return NotFoundError(f"Not found in PagerDuty: {path}", code)
        elif code == 429:
            msg = "PagerDuty rate limit exceeded (429) and retries were exhausted. Try again in a minute."
        elif code >= 500:
            msg = f"PagerDuty server error ({code}) on {path}. Try again shortly."
        else:
            msg = f"PagerDuty request to {path} failed ({code})"
        if detail and code not in (401, 429):
            msg += f" {detail}"
        return PagerDutyError(msg, code)
