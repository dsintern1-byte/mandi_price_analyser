"""data.gov.in client for one (day, commodity) at a time.

Request:   GET {base}/{resource_id}?api-key=..&format=json&offset=..&limit=..
               &filters[State]=Rajasthan&filters[Commodity]=Wheat&filters[Arrival_Date]=15/03/2025
Response:  {"records": [...], "total": N, "count": n, "offset": .., "limit": ..}

Safeguards:
  * retries with exponential backoff for timeouts, 429 and 5xx (Retry-After honoured);
  * 401/403 and other 4xx are NOT retried (retrying cannot help);
  * paging follows the rows actually returned plus the reported total, because the server may
    cap `limit` below what we ask for;
  * if the API ignores the date filter (returns other dates), the request is aborted rather than
    letting wrong-date rows near the CSVs;
  * the API key is redacted from every message.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date

import requests

from .commodities import HistCommodity
from .settings import HistSettings
from .validate import normalize_keys, parse_date

RETRY_STATUS = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 530}
_SECRET = re.compile(r"(api[-_]?key=)[^&\s'\"]+", re.IGNORECASE)

# (state field, commodity field, date field). data.gov.in resources differ in spelling.
FILTER_STYLES = (
    ("State", "Commodity", "Arrival_Date"),
    ("state", "commodity", "arrival_date"),
    ("state.keyword", "commodity", "arrival_date"),
)


def redact(text) -> str:
    return _SECRET.sub(r"\1***", str(text))


class ApiError(Exception):
    """Any failure talking to the API."""


class AuthError(ApiError):
    """401/403: the key is missing, wrong or not allowed. Retrying cannot help."""


class TransientError(ApiError):
    """Network/timeout/5xx/bad-body failure that survived every retry."""


class BadRequestError(ApiError):
    """HTTP 4xx other than 401/403/429 (often: unknown filter field)."""


class FilterIgnoredError(ApiError):
    """The API returned rows that do not belong to the requested date: the filter did nothing."""


@dataclass
class DayFetch:
    records: list[dict] = field(default_factory=list)   # raw API rows, untouched
    requests: int = 0
    failed_requests: int = 0
    pages: int = 0
    total_reported: int | None = None
    api_name: str | None = None
    warnings: list[str] = field(default_factory=list)


class HistClient:
    def __init__(self, cfg: HistSettings, session: requests.Session | None = None,
                 sleep=time.sleep, style: tuple[str, str, str] | None = None):
        self.cfg = cfg
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": cfg.user_agent, "Accept": "*/*"})
        self.session = session
        self.sleep = sleep
        self.style = style or FILTER_STYLES[0]
        self._learned_names: dict[str, str] = {}
        self.requests = 0
        self.failed_requests = 0
        self.last_status: int | None = None      # HTTP status of the most recent response (diagnostics)
        self.last_elapsed: float | None = None   # seconds the most recent request took

    # ------------------------------------------------------------------ low level
    @property
    def url(self) -> str:
        return f"{self.cfg.base_url.rstrip('/')}/{self.cfg.resource_id}"

    def _delay(self, attempt: int, retry_after) -> float:
        if retry_after:
            try:
                return min(float(retry_after), 120.0)
            except (TypeError, ValueError):
                pass
        return self.cfg.backoff_seconds * (2 ** attempt)

    def get_json(self, params: dict, retries: int | None = None) -> dict:
        retries = self.cfg.retries if retries is None else retries
        last: Exception | None = None
        for attempt in range(retries + 1):
            self.requests += 1
            retry_after = None
            started = time.monotonic()
            self.last_status = None
            try:
                resp = self.session.get(self.url, params=params,
                                        timeout=(self.cfg.connect_timeout, self.cfg.read_timeout))
                self.last_status = getattr(resp, "status_code", None)
            except requests.exceptions.Timeout:
                last = TransientError(f"timed out after {self.cfg.read_timeout}s")
            except requests.exceptions.RequestException as exc:
                last = TransientError(f"request failed: {redact(exc)}")
            else:
                status = resp.status_code
                self.last_elapsed = time.monotonic() - started
                if status in (401, 403):
                    self.failed_requests += 1
                    raise AuthError(f"access denied (HTTP {status}); check DATA_GOV_API_KEY")
                if status in RETRY_STATUS:
                    retry_after = (getattr(resp, "headers", None) or {}).get("Retry-After")
                    last = TransientError(f"server error (HTTP {status})")
                elif status >= 400:
                    self.failed_requests += 1
                    raise BadRequestError(f"request rejected (HTTP {status})")
                else:
                    try:
                        payload = resp.json()
                    except (ValueError, json.JSONDecodeError):
                        last = TransientError("response was not valid JSON")
                    else:
                        return self._check_payload(payload)
            self.last_elapsed = time.monotonic() - started
            self.failed_requests += 1
            if attempt < retries:
                self.sleep(self._delay(attempt, retry_after))
        raise last if isinstance(last, ApiError) else TransientError("request failed")

    @staticmethod
    def _check_payload(payload) -> dict:
        if not isinstance(payload, dict):
            raise ApiError(f"unexpected response type {type(payload).__name__}")
        if str(payload.get("status", "")).lower() == "error" or ("error" in payload and "records" not in payload):
            raise ApiError(f"API error: {redact(payload.get('message') or payload.get('error'))}")
        if not isinstance(payload.get("records"), list):
            raise ApiError(f"unexpected response shape (top-level keys: {sorted(payload)[:6]})")
        return payload

    # ------------------------------------------------------------------ filters
    def _filters(self, api_name: str, day: date | None) -> dict:
        st, co, dt = self.style
        f = {f"filters[{st}]": self.cfg.state, f"filters[{co}]": api_name}
        if day is not None:
            f[f"filters[{dt}]"] = day.strftime("%d/%m/%Y")
        return f

    def _params(self, filters: dict, offset: int, limit: int) -> dict:
        return {"api-key": self.cfg.api_key, "format": "json", "offset": offset, "limit": limit, **filters}

    # ------------------------------------------------------------------ one request (diagnostics)
    def probe_one(self, api_name: str, day: date | None, limit: int = 5, retries: int = 0) -> dict:
        """A single small request, no retries by default; used by the probe command."""
        return self.get_json(self._params(self._filters(api_name, day), 0, limit), retries=retries)

    # ------------------------------------------------------------------ paging
    def _paginate(self, filters: dict, day: date | None, out: DayFetch) -> list[dict]:
        rows: list[dict] = []
        offset, previous = 0, None
        for page in range(self.cfg.max_pages):
            # A failure on any page propagates: a half-read day must never be recorded as complete.
            payload = self.get_json(self._params(filters, offset, self.cfg.page_size))
            out.pages += 1
            batch = payload["records"]
            if page == 0:
                try:
                    out.total_reported = int(payload.get("total"))
                except (TypeError, ValueError):
                    out.total_reported = None
                if day is not None and batch and not any(
                        parse_date(normalize_keys(r).get("date")) == day for r in batch if isinstance(r, dict)):
                    raise FilterIgnoredError(
                        f"API returned {len(batch)} rows but none dated {day}; the date filter looks ignored "
                        f"(filter style {self.style[2]!r})")
            if not batch:
                break
            if previous is not None and batch == previous:
                raise ApiError("API ignored offset (a page repeated); refusing to store a partial day")
            rows.extend(batch)
            offset += len(batch)
            previous = batch
            if out.total_reported is not None and offset >= out.total_reported:
                break
        else:
            raise ApiError(f"more than {self.cfg.max_pages} pages for one day; raise HIST_MAX_PAGES")
        if out.total_reported is not None and len(rows) < out.total_reported:
            raise ApiError(f"read {len(rows)} of {out.total_reported} reported rows; day is incomplete")
        return rows

    # ------------------------------------------------------------------ public
    def fetch_day(self, commodity: HistCommodity, day: date) -> DayFetch:
        """All rows for one commodity on one date. Raises on anything that leaves the day incomplete,
        so a day is only ever recorded as done when it was read in full."""
        names = ([self._learned_names[commodity.name]] if commodity.name in self._learned_names
                 else list(commodity.api_names))
        out = DayFetch()
        before_req, before_fail = self.requests, self.failed_requests
        try:
            for name in names:
                rows = self._paginate(self._filters(name, day), day, out)
                if rows:
                    self._learned_names[commodity.name] = name
                    out.records, out.api_name = rows, name
                    return out
            return out
        finally:
            out.requests = self.requests - before_req
            out.failed_requests = self.failed_requests - before_fail

    def detect_style(self, commodity: HistCommodity, sample_days: list[date]) -> tuple[tuple, list[str]]:
        """Find the filter spelling this resource accepts. Returns (style, evidence lines).
        A style is confirmed only when it returns rows whose date matches the one requested."""
        evidence: list[str] = []
        original = self.style
        for style in FILTER_STYLES:
            self.style = style
            for day in sample_days:
                try:
                    payload = self.probe_one(commodity.api_names[0], day)
                except BadRequestError as exc:
                    evidence.append(f"{style}: {exc}")
                    break
                except FilterIgnoredError:  # pragma: no cover  (probe_one does not page)
                    break
                rows = payload["records"]
                if any(parse_date(normalize_keys(r).get("date")) == day for r in rows if isinstance(r, dict)):
                    evidence.append(f"{style}: confirmed on {day} ({len(rows)} sample rows)")
                    return style, evidence
                if rows:
                    evidence.append(f"{style}: returned rows for other dates on {day} (filter ignored)")
                    break
                evidence.append(f"{style}: valid response, 0 rows on {day}")
        self.style = original
        return original, evidence + ["no filter style confirmed with matching rows"]
