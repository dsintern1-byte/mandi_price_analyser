"""e-NAM (enam.gov.in): secondary VERIFICATION source - it never writes prices.

e-NAM publishes a public dashboard but no documented, stable price API, and Rajasthan is currently
migrating to eNAM 2.0. So this source is off by default and nothing is guessed: it becomes active
only when ENAM_ENABLED=true and ENAM_DATA_URL points at a JSON endpoint you can legitimately use
(returning a list of rows, or an object holding the list under ENAM_RECORDS_KEY). Rows may use any
of the common field spellings (see sources.base.normalize_record).

Independently of the data URL it records whether enam.gov.in is reachable at all, so the dashboard
can say "accessible / not accessible" honestly.
"""
from __future__ import annotations

import requests

from ..config import settings
from .base import VERIFICATION, ApiError, Source, SourceResult, normalize_record
from .http import HttpClient


class EnamSource(Source):
    name, label, role, priority = "enam", "e-NAM (verification)", VERIFICATION, 90

    def __init__(self, http: HttpClient | None = None, enabled: bool | None = None,
                 data_url: str | None = None, records_key: str | None = None,
                 probe_url: str | None = None):
        self.http = http or HttpClient()
        self.enabled = settings.enam_enabled if enabled is None else enabled
        self.data_url = settings.enam_data_url if data_url is None else data_url
        self.records_key = records_key or settings.enam_records_key
        self.probe_url = probe_url or settings.enam_probe_url

    def configured(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "off (e-NAM has no documented public price API; set ENAM_ENABLED=true and ENAM_DATA_URL to use one)"
        if not (self.data_url or "").strip():
            return False, "ENAM_DATA_URL is not set"
        return True, ""

    def probe(self) -> tuple[bool, str]:
        """Is the e-NAM site reachable right now? (No data is read.)"""
        try:
            resp = self.http.session.get(self.probe_url, timeout=self.http.timeout)
        except requests.exceptions.RequestException as exc:
            return False, f"not reachable ({type(exc).__name__})"
        code = getattr(resp, "status_code", 0)
        return (code < 400), f"HTTP {code}"

    def fetch(self, state: str, commodity_name: str) -> SourceResult:
        self.http.reset_counters()
        result = SourceResult()
        try:
            payload = self.http.get_json(self.data_url, {"state": state, "commodity": commodity_name})
        finally:
            result.requests, result.failed_requests = self.http.requests, self.http.failed_requests
        rows = payload.get(self.records_key) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ApiError("unexpected e-NAM response shape")
        result.pages = 1
        result.records = [normalize_record(r) for r in rows]
        return result
