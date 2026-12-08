"""Thin PagerDuty REST API client.

Everything HTTP-specific lives here, so the tool logic in `tools.py` only deals
with Python dicts:

- auth + API version headers
- offset pagination (`limit` / `offset` / `more`)
- retries: HTTP 429 (honouring `ratelimit-reset` / `Retry-After`), 5xx and
  network errors, with a capped backoff
- HTTP errors, and responses that aren't the JSON we expect, mapped to
  `PagerDutyError` with a message a human (or an LLM) can act on
- an optional overall deadline (`with_deadline`): every request and retry
  wait is cut to the time left, so one tool call can't run for minutes
"""

from __future__ import annotations

import copy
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
        clock: Callable[[], float] = time.monotonic,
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
        self._timeout = timeout
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._deadline: float | None = None
        self._time_limit: float | None = None

    def close(self) -> None:
        self._http.close()

    def with_deadline(self, seconds: float) -> PagerDutyClient:
        """A view of this client (same connection pool) whose calls must finish within `seconds`.

        Don't close the view: it shares the underlying connection pool.
        """
        bounded = copy.copy(self)
        bounded._deadline = self._clock() + seconds
        bounded._time_limit = seconds
        return bounded

    def _remaining(self, path: str) -> float | None:
        """Seconds left before the deadline (None = no deadline); raises once it has passed."""
        if self._deadline is None:
            return None
        left = self._deadline - self._clock()
        if left <= 0:
            raise PagerDutyError(f"Gave up on {path}: the {self._time_limit:g}s time limit for this call ran out.")
        return left

    # ------------------------------------------------------------------ core

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a path and return the decoded JSON body, retrying transient failures."""
        attempt = 0
        while True:
            left = self._remaining(path)
            timeout = self._timeout if left is None else min(self._timeout, left)
            try:
                resp = self._http.get(path, params=params, timeout=timeout)
            except httpx.TransportError as exc:
                error = PagerDutyError(f"Could not reach PagerDuty ({exc.__class__.__name__}): {exc}")
                if attempt >= self._max_retries:
                    raise error from exc
                self._backoff(attempt, None, path, error)
                attempt += 1
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= self._max_retries:
                    raise self._error_for(resp)
                self._backoff(attempt, resp, path, self._error_for(resp))
                attempt += 1
                continue

            if resp.status_code >= 400:
                raise self._error_for(resp)
            try:
                body = resp.json()
            except ValueError:
                raise PagerDutyError(
                    f"PagerDuty returned a response for {path} that is not JSON ({resp.status_code}).", resp.status_code
                ) from None
            if not isinstance(body, dict):
                raise PagerDutyError(f"PagerDuty returned an unexpected response for {path}.", resp.status_code)
            return body

    def get_object(self, path: str, key: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a single object (e.g. `/incidents/X` -> body["incident"]), checking it is there."""
        obj = self.get(path, params).get(key)
        if not isinstance(obj, dict):
            raise PagerDutyError(f"PagerDuty's response for {path} has no '{key}'.")
        return obj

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
            if not isinstance(page, list):
                raise PagerDutyError(f"PagerDuty's response for {path} has no '{key}' list.")
            items.extend(page)
            if max_items is not None and len(items) >= max_items:
                return items[:max_items]
            if not body.get("more") or not page:
                return items
            offset += len(page)

    # --------------------------------------------------------------- helpers

    def _backoff(self, attempt: int, resp: httpx.Response | None, path: str, error: PagerDutyError) -> None:
        """Wait before retrying; give up with `error` if the wait would pass the deadline."""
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
        left = self._remaining(path)
        if left is not None and delay >= left:
            raise error  # retrying would only run out the clock
        status = resp.status_code if resp is not None else "network error"
        log.warning("PagerDuty request failed (%s); retrying in %.1fs", status, delay)
        self._sleep(delay)

    @staticmethod
    def _error_for(resp: httpx.Response) -> PagerDutyError:
        detail = ""
        try:
            err = resp.json().get("error") or {}
            detail = str(err.get("message", ""))
            if err.get("errors"):
                detail += ": " + "; ".join(map(str, err["errors"]))
        except (ValueError, AttributeError, TypeError):  # not JSON, or not PagerDuty's error shape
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
