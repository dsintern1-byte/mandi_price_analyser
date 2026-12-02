"""Row validation.

Stage 1 (here, before anything is stored): is this a well-formed Rajasthan row for the commodity
and date we asked for, with real positive prices in a plausible Rs/quintal range?
Stage 2 (ml_prep): stricter consistency checks used only when preparing training data.

Rows that fail are returned with a reason code; the caller logs them. Nothing is repaired.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .commodities import BY_NAME, HistCommodity, normalize

_ALIASES = {
    "date": ("arrival_date", "date", "price_date", "arrivaldate", "reported_date"),
    "state": ("state", "state_name"),
    "district": ("district", "district_name"),
    "market": ("market", "market_name", "mandi", "apmc"),
    "commodity": ("commodity", "commodity_name"),
    "variety": ("variety", "variety_name"),
    "grade": ("grade", "grade_name"),
    "min_price": ("min_price", "minimum_price", "min"),
    "max_price": ("max_price", "maximum_price", "max"),
    "modal_price": ("modal_price", "model_price", "modal", "avg_price"),
}

_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y")


def _norm_key(key) -> str:
    k = str(key).strip().lower().replace("_x0020_", "_").replace("x0020", "")
    return re.sub(r"[\s\-]+", "_", k)


def normalize_keys(raw: dict) -> dict:
    """Map any known field spelling (Arrival_Date / arrival_date ...) to the common names.
    A field the source did not send stays absent."""
    lowered = {_norm_key(k): v for k, v in raw.items()}
    out = {}
    for target, aliases in _ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                out[target] = lowered[alias]
                break
    return out


def parse_date(value) -> date | None:
    text = str(value or "").strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_price(value) -> Decimal | None:
    text = str(value if value is not None else "").strip().replace(",", "")
    if text == "" or text.upper() in {"NA", "N/A", "NULL", "NONE", "-"}:
        return None
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def format_price(d: Decimal) -> str:
    return f"{d.normalize():f}"


def clean_text(value) -> str:
    return " ".join(str(value if value is not None else "").split())


@dataclass(frozen=True)
class Checked:
    row: dict | None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.row is not None


def validate_row(raw: dict, *, state: str, expected_commodity: HistCommodity | None = None,
                 expected_date: date | None = None) -> Checked:
    """Stage-1 validation. Returns the canonical row (strings, ISO date) or a reason code."""
    if not isinstance(raw, dict):
        return Checked(None, "not_an_object")
    r = normalize_keys(raw)

    if clean_text(r.get("state")).casefold() != state.casefold():
        return Checked(None, "wrong_state")

    canon = normalize(r.get("commodity"))
    if canon is None:
        return Checked(None, "unsupported_commodity")
    if expected_commodity is not None and canon != expected_commodity.name:
        return Checked(None, "commodity_mismatch")
    commodity = BY_NAME[canon]

    d = parse_date(r.get("date"))
    if d is None:
        return Checked(None, "bad_date")
    if expected_date is not None and d != expected_date:
        return Checked(None, "date_mismatch")

    market = clean_text(r.get("market"))
    if not market:
        return Checked(None, "missing_market")

    prices = {}
    for field in ("min_price", "max_price", "modal_price"):
        raw_price = r.get(field)
        p = parse_price(raw_price)
        if p is None:
            return Checked(None, "price_missing" if clean_text(raw_price) == "" else "price_non_numeric")
        if p <= 0:
            return Checked(None, "price_non_positive")
        if not (commodity.price_floor <= p <= commodity.price_ceiling):
            return Checked(None, "price_out_of_range")
        prices[field] = format_price(p)

    return Checked({
        "date": d.isoformat(),
        "state": state,                       # canonical spelling
        "district": clean_text(r.get("district")),
        "market": market,
        "commodity": commodity.name,
        "variety": clean_text(r.get("variety")),
        "grade": clean_text(r.get("grade")),
        **prices,
    })


def check_price_order(row: dict) -> str | None:
    """Stage-2 rule: min <= modal <= max. Returns a reason code or None."""
    lo, mo, hi = (Decimal(row["min_price"]), Decimal(row["modal_price"]), Decimal(row["max_price"]))
    if lo > hi:
        return "min_above_max"
    if mo < lo:
        return "modal_below_min"
    if mo > hi:
        return "modal_above_max"
    return None
