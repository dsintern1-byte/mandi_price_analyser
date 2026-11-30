"""Official data.gov.in (Agmarknet) mandi price API, plain and variety-wise.

Request:  GET {base}/{resource_id}?api-key=..&format=json&offset=..&limit=..
              &filters[state.keyword]=Rajasthan&filters[commodity]=Wheat
Response: {"records": [...], "total": N, "count": n, "limit": ..., "offset": ...}
Fields:   state, district, market, commodity, variety, grade, arrival_date (dd/mm/yyyy),
          min_price, max_price, modal_price   (Rs per quintal)

The exact filter field spelling differs between resources, so a few are tried (and the one that
works is remembered). If server-side commodity filtering gives nothing under any spelling, the
whole state is read once per run and the commodity is picked out locally, so a naming quirk
cannot silently hide a crop.
"""
from __future__ import annotations

import logging

from ..commodities import BY_NAME, normalize_commodity
from ..config import settings
from .base import (ADDITIONAL, PRIMARY, ApiError, Source, SourceAuthError, SourceResult,
                   TransientError, normalize_record)
from .http import HttpClient, redact

logger = logging.getLogger(__name__)

# (state filter field, commodity filter field) combinations, most likely first
FILTER_STYLES = (("state.keyword", "commodity"), ("state", "commodity"), ("State", "Commodity"))

# Names the official Agmarknet feed uses (the registry's alias list also matches any spelling
# that comes back, so these only decide what we ask for).
OFFICIAL_NAMES = {
    "Wheat": ("Wheat",),
    "Mustard": ("Mustard",),
    "Bajra": ("Bajra(Pearl Millet/Cumbu)", "Bajra"),
    "Soybean": ("Soyabean", "Soybean"),
    "Gram": ("Bengal Gram(Gram)(Whole)", "Gram", "Chana"),
}


class DataGovSource(Source):
    def __init__(self, name="datagov", label="data.gov.in (official mandi prices)", role=PRIMARY,
                 priority=0, resource_id: str | None = None, api_key: str | None = None,
                 base_url: str | None = None, http: HttpClient | None = None,
                 page_size: int | None = None, max_pages: int | None = None, enabled: bool = True):
        self.name, self.label, self.role, self.priority = name, label, role, priority
        self.resource_id = resource_id if resource_id is not None else settings.data_gov_resource_id
        self.api_key = api_key if api_key is not None else settings.data_gov_api_key
        self.base_url = (base_url or settings.data_gov_base_url).rstrip("/")
        self.http = http or HttpClient()
        self.page_size = page_size or settings.data_gov_page_size
        self.max_pages = max_pages or settings.data_gov_max_pages
        self.enabled = enabled
        self._style: tuple[str, str] | None = None
        self._scan: list[dict] | None = None

    # ------------------------------------------------------------------ interface
    def configured(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "disabled in settings"
        if not (self.api_key or "").strip():
            return False, "DATA_GOV_API_KEY is not set (free key: data.gov.in > My Account)"
        if not (self.resource_id or "").strip():
            return False, "resource id is not set"
        return True, ""

    def begin_run(self) -> None:
        self._scan = None

    def api_names(self, commodity: str) -> tuple[str, ...]:
        return OFFICIAL_NAMES.get(commodity) or BY_NAME[commodity].api_names

    # ------------------------------------------------------------------ paging
    def _url(self) -> str:
        return f"{self.base_url}/{self.resource_id}"

    def _page(self, extra: dict, offset: int) -> dict:
        params = {"api-key": self.api_key, "format": "json", "offset": offset,
                  "limit": self.page_size}
        params.update(extra)
        payload = self.http.get_json(self._url(), params)
        if not isinstance(payload, dict):
            raise ApiError(f"unexpected response type {type(payload).__name__}")
        if payload.get("status") == "error" or ("error" in payload and "records" not in payload):
            raise ApiError(f"API error: {redact(payload.get('message') or payload.get('error'))}")
        if not isinstance(payload.get("records"), list):
            raise ApiError(f"unexpected response shape (top-level: {sorted(payload)[:6]})")
        return payload

    def _paginate(self, extra: dict, result: SourceResult) -> list[dict]:
        """Read every page. The server may cap `limit` below what we asked for, so paging follows
        the number of rows actually returned and the reported total, not our page size."""
        rows: list[dict] = []
        offset, previous = 0, None
        for page in range(self.max_pages):
            try:
                payload = self._page(extra, offset)
            except ApiError as exc:
                if page == 0:
                    raise
                result.warnings.append(f"page {page + 1} failed ({exc}); kept the {len(rows)} rows already read")
                return rows
            batch = payload["records"]
            result.pages += 1
            if not batch:
                break
            if previous is not None and batch == previous:
                result.warnings.append("API ignored offset (page repeated); stopped paging")
                break
            rows.extend(batch)
            offset += len(batch)
            previous = batch
            try:
                total = int(payload.get("total"))
            except (TypeError, ValueError):
                total = None
            if total is not None and offset >= total:
                break
        else:
            result.warnings.append(f"stopped after {self.max_pages} pages (raise DATA_GOV_MAX_PAGES for more)")
        return rows

    # ------------------------------------------------------------------ fetching
    def _filtered(self, state: str, commodity_name: str, result: SourceResult) -> list[dict]:
        styles = [self._style] if self._style else list(FILTER_STYLES)
        last_error = None
        for st_field, co_field in styles:
            extra = {f"filters[{st_field}]": state, f"filters[{co_field}]": commodity_name}
            try:
                rows = self._paginate(extra, result)
            except (SourceAuthError, TransientError):
                raise            # the source is down / rejects our key: other spellings can't help
            except ApiError as exc:
                last_error = exc  # e.g. HTTP 400 for an unknown filter field: try the next style
                continue
            if rows:
                self._style = (st_field, co_field)
                return rows
        if last_error and not result.pages:
            raise last_error
        return []

    def _state_scan(self, state: str, result: SourceResult) -> list[dict]:
        if self._scan is None:
            extra = {f"filters[{(self._style or FILTER_STYLES[0])[0]}]": state}
            self._scan = self._paginate(extra, result)
        return self._scan

    def fetch(self, state: str, commodity_name: str) -> SourceResult:
        self.http.reset_counters()
        result = SourceResult()
        try:
            rows = self._filtered(state, commodity_name, result)
            if not rows:
                # Server-side filter found nothing: pick the commodity out of the state-wide data.
                target = normalize_commodity(commodity_name)
                rows = [r for r in self._state_scan(state, result)
                        if normalize_commodity(normalize_record(r).get("commodity")) == target]
                if rows:
                    result.warnings.append(f"{commodity_name}: server-side commodity filter returned nothing; "
                                           "found it in the state-wide scan")
        finally:
            result.requests, result.failed_requests = self.http.requests, self.http.failed_requests
        result.records = [normalize_record(r) for r in rows]
        return result


def build_variety_source(http: HttpClient | None = None) -> DataGovSource:
    return DataGovSource(
        name="datagov_variety", label="data.gov.in (variety-wise daily prices)", role=ADDITIONAL,
        priority=1, resource_id=settings.data_gov_variety_resource_id, http=http,
        enabled=settings.data_gov_variety_enabled)
