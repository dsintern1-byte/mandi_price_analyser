"""Common source interface and the error types the ingestion pipeline understands."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..commodities import BY_NAME
from ..services.api_client import ApiError   # one failure type for every source


class SourceAuthError(ApiError):
    """Credentials missing/rejected (HTTP 401/403). Retrying cannot help."""


class TransientError(ApiError):
    """Network/timeout/5xx/bad-body failure that survived all retries. The source itself looks
    down, so trying other spellings or filter styles against it is pointless."""


class SourceNotConfigured(ApiError):
    """The source needs configuration (e.g. an API key) before it can be used."""


@dataclass
class SourceResult:
    """Records are already in the common shape: date, state, district, market, commodity,
    variety, grade, min_price, max_price, modal_price. Validation happens later, in one place."""
    records: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requests: int = 0
    failed_requests: int = 0
    pages: int = 0


# role -> used for what
PRIMARY, ADDITIONAL, VERIFICATION = "primary", "additional", "verification"


class Source:
    """Subclass and implement fetch(). Everything else has safe defaults."""
    name = "source"
    label = "Source"
    role = ADDITIONAL
    priority = 50                  # lower number wins when two sources disagree about a price

    def configured(self) -> tuple[bool, str]:
        """(usable, explanation when not usable)."""
        return True, ""

    def begin_run(self) -> None:
        """Called once at the start of a refresh (reset per-run caches)."""

    def api_names(self, commodity: str) -> tuple[str, ...]:
        """Spellings to ask this source for, in order."""
        return BY_NAME[commodity].api_names

    def fetch(self, state: str, commodity_name: str) -> SourceResult:  # pragma: no cover
        raise NotImplementedError


_KEY_ALIASES = {
    "date": ("arrival_date", "date", "price_date", "arrivaldate", "reported_date"),
    "state": ("state", "state_name"),
    "district": ("district", "district_name"),
    "market": ("market", "market_name", "mandi", "apmc"),
    "commodity": ("commodity", "commodity_name"),
    "variety": ("variety", "variety_name"),
    "grade": ("grade",),
    "min_price": ("min_price", "minimum_price", "min"),
    "max_price": ("max_price", "maximum_price", "max"),
    "modal_price": ("modal_price", "model_price", "modal", "avg_price"),
}


def _norm_key(key) -> str:
    k = str(key).strip().lower().replace("_x0020_", "_").replace("x0020", "")
    return re.sub(r"[\s\-]+", "_", k)


def normalize_record(raw: dict) -> dict:
    """Map a source row with any of the known field spellings to the common field names.

    Nothing is invented: a field the source did not provide stays absent (validation then treats
    it as missing). Values are passed through untouched; validation parses and checks them."""
    if not isinstance(raw, dict):
        return raw
    lowered = {_norm_key(k): v for k, v in raw.items()}
    out = {}
    for target, aliases in _KEY_ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                out[target] = lowered[alias]
                break
    return out
