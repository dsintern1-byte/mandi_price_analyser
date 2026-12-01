"""The original mandi mirror (api.dharun.dev). Kept so existing deployments keep working; it is
the lowest-priority price source because it is a third-party copy of the official data."""
from __future__ import annotations

from ..config import settings
from ..services.api_client import ApiError, MandiApiClient
from .base import ADDITIONAL, Source, SourceResult, TransientError


class LegacySource(Source):
    def __init__(self, client=None, name="legacy", label="Mandi mirror API (api.dharun.dev)",
                 priority=2, enabled: bool | None = None):
        self.client = client
        self.name, self.label, self.role, self.priority = name, label, ADDITIONAL, priority
        self.enabled = settings.legacy_source_enabled if enabled is None else enabled

    def configured(self) -> tuple[bool, str]:
        return (True, "") if self.enabled else (False, "disabled in settings")

    def fetch(self, state: str, commodity_name: str) -> SourceResult:
        return self._fetch(state, commodity_name, market_date=None)

    def fetch_for_date(self, state: str, commodity_name: str, market_date) -> SourceResult:
        """Fetch one historical date; the mirror documents a rolling 30-day window."""
        return self._fetch(state, commodity_name, market_date=market_date)

    def _fetch(self, state: str, commodity_name: str, market_date=None) -> SourceResult:
        if self.client is None:
            self.client = MandiApiClient()
        result = SourceResult(requests=1)
        try:
            got = (self.client.fetch(state, commodity_name) if market_date is None
                   else self.client.fetch(state, commodity_name, market_date=market_date))
        except ApiError as exc:
            result.failed_requests = 1
            if str(exc).startswith("request failed"):
                # network error / HTTP 5xx (e.g. Cloudflare 530): the mirror is down, so asking it
                # again under another crop spelling would only waste time.
                raise TransientError(str(exc)) from exc
            raise
        result.records = list(got.records)
        result.warnings = list(got.warnings)
        result.pages = max(1, 1 + sum(1 for w in got.warnings if "page" in w))
        return result
