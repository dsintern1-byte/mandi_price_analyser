"""One HTTP helper for every source: timeouts, retries with backoff, request accounting and
API-key redaction (keys must never reach logs, the database or the dashboard)."""
from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

from ..config import settings
from .base import ApiError, SourceAuthError, TransientError

logger = logging.getLogger(__name__)

_SECRET = re.compile(r"(api[-_]?key=)[^&\s'\"]+", re.IGNORECASE)
# data.gov.in never answers requests that carry the default "python-requests" User-Agent but answers
# a curl-style agent in about a second, so sessions created here send one (SOURCE_USER_AGENT overrides).
DEFAULT_USER_AGENT = os.environ.get("SOURCE_USER_AGENT") or "curl/8.4.0"
RETRY_STATUS = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 530}


def redact(text) -> str:
    return _SECRET.sub(r"\1***", str(text))


class HttpClient:
    """GET JSON with accounting. `requests`/`failed_requests` count every attempt."""

    def __init__(self, session: requests.Session | None = None, retries: int | None = None,
                 backoff: float | None = None, connect_timeout: int | None = None,
                 read_timeout: int | None = None, sleep=time.sleep):
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*"})
        self.session = session
        self.retries = settings.source_retries if retries is None else retries
        self.backoff = settings.source_backoff_seconds if backoff is None else backoff
        self.timeout = (connect_timeout or settings.source_connect_timeout,
                        read_timeout or settings.source_read_timeout)
        self.sleep = sleep
        self.requests = 0
        self.failed_requests = 0

    def reset_counters(self) -> None:
        self.requests = self.failed_requests = 0

    def _delay(self, attempt: int, retry_after) -> float:
        if retry_after:
            try:
                return min(float(retry_after), 60.0)
            except (TypeError, ValueError):
                pass
        return self.backoff * (2 ** attempt)

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            self.requests += 1
            retry_after = None
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.exceptions.Timeout as exc:
                last = ApiError(f"request timed out after {self.timeout[1]}s")
                logger.warning("timeout (%s): %s", attempt + 1, redact(exc))
            except requests.exceptions.RequestException as exc:
                last = ApiError(f"request failed: {redact(exc)}")
                logger.warning("request error (%s): %s", attempt + 1, redact(exc))
            else:
                status = getattr(resp, "status_code", 200)
                if status in (401, 403):
                    self.failed_requests += 1
                    raise SourceAuthError(f"access denied (HTTP {status}); check the API key")
                if status in RETRY_STATUS:
                    retry_after = getattr(resp, "headers", {}).get("Retry-After") if getattr(resp, "headers", None) else None
                    last = ApiError(f"server error (HTTP {status})")
                elif status >= 400:
                    self.failed_requests += 1
                    raise ApiError(f"request rejected (HTTP {status})")
                else:
                    try:
                        return resp.json()
                    except (ValueError, json.JSONDecodeError):
                        # A 200 with a non-JSON body (HTML error page, empty) is a failed attempt.
                        last = ApiError("response was not valid JSON")
            self.failed_requests += 1
            if attempt < self.retries:
                self.sleep(self._delay(attempt, retry_after))
        raise TransientError(str(last) if last else "request failed")
