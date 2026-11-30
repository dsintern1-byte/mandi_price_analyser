"""Secondary verification: compare stored prices with an independent source (e-NAM).

Verification only reports agreement; it never inserts, updates or deletes a price.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from statistics import mean

from sqlalchemy import select

from ..commodities import COMMODITY_NAMES
from ..config import settings
from ..models import MandiPrice, PriceVerification, SourceFetchLog
from ..sources.base import ApiError, Source
from .validation import validate_record

logger = logging.getLogger(__name__)

_NOISE = re.compile(r"\b(apmc|mandi|market|krishi|upaj|samiti|yard|sub)\b")


def norm_market(name: str) -> str:
    """'Kota APMC' / 'KOTA (Mandi)' / 'kota' -> 'kota' so differently-labelled markets can match."""
    text = re.sub(r"\([^)]*\)", " ", str(name or "").casefold())
    text = _NOISE.sub(" ", text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _avg_by_key(rows: list[dict]) -> dict[tuple, float]:
    acc: dict[tuple, list[float]] = {}
    for r in rows:
        if r.get("modal_price") is not None:
            acc.setdefault((r["price_date"], norm_market(r["market"])), []).append(float(r["modal_price"]))
    return {k: mean(v) for k, v in acc.items()}


def compare(stored: list[dict], external: list[dict], tolerance_pct: float) -> dict:
    """Match on (date, normalised market) and compare average modal prices."""
    a, b = _avg_by_key(stored), _avg_by_key(external)
    compared = matched = diffs = 0
    unmatched = sum(1 for k in b if k not in a)
    sample: list[str] = []
    for key, ext in sorted(b.items()):
        if key not in a:
            continue
        compared += 1
        base = a[key]
        pct = abs(ext - base) / base * 100 if base else None
        if pct is not None and pct <= tolerance_pct:
            matched += 1
        else:
            diffs += 1
            if len(sample) < 5:
                sample.append(f"{key[1]} {key[0]}: stored {base:.0f} vs verifier {ext:.0f}")
    return {"compared": compared, "matched": matched, "discrepancies": diffs,
            "unmatched": unmatched, "sample": sample}


def _log(db, run_id, source, commodity, status, started, finished, requests=0, failed=0,
         fetched=0, valid=0, rejected=0, latest=None, error=None):
    db.add(SourceFetchLog(
        run_id=run_id, source=source, commodity=commodity, status=status, requests=requests,
        failed_requests=failed, pages=1 if requests else 0, records_fetched=fetched,
        records_valid=valid, records_rejected=rejected, latest_price_date=latest,
        error_message=error, started_at=started, finished_at=finished))


def run_all(db, verifiers: list[Source], run_id: int, now: datetime) -> None:
    for src in verifiers:
        # 1) Is the site reachable at all? (one cheap request, recorded for the dashboard)
        probe = getattr(src, "probe", None)
        if probe:
            ok, detail = probe()
            _log(db, run_id, src.name, "(site)", "ok" if ok else "failed", now, now,
                 requests=1, failed=0 if ok else 1, error=None if ok else detail)
        usable, _ = src.configured()
        if not usable:
            continue
        # 2) Compare prices, commodity by commodity
        for commodity in COMMODITY_NAMES:
            started = now
            try:
                result = src.fetch(settings.target_state, src.api_names(commodity)[0])
            except ApiError as exc:
                _log(db, run_id, src.name, commodity, "failed", started, now, failed=1, error=str(exc))
                continue
            rows, rejected = [], 0
            for raw in result.records:
                row, _ = validate_record(raw, expected_state=settings.target_state,
                                         expected_commodity=commodity)
                if row is None:
                    rejected += 1
                else:
                    rows.append(row)
            if not rows:
                _log(db, run_id, src.name, commodity, "empty", started, now, result.requests,
                     result.failed_requests, len(result.records), 0, rejected)
                continue
            dates = {r["price_date"] for r in rows}
            stored = [
                {"price_date": o.price_date, "market": o.market, "modal_price": o.modal_price}
                for o in db.execute(select(MandiPrice).where(
                    MandiPrice.commodity == commodity, MandiPrice.state == settings.target_state,
                    MandiPrice.price_date.in_(dates))).scalars()
            ]
            res = compare(stored, rows, settings.verify_tolerance_pct)
            db.add(PriceVerification(
                run_id=run_id, source=src.name, commodity=commodity, compared=res["compared"],
                matched=res["matched"], discrepancies=res["discrepancies"], unmatched=res["unmatched"],
                tolerance_pct=settings.verify_tolerance_pct,
                sample="; ".join(res["sample"]) or None, checked_at=now))
            _log(db, run_id, src.name, commodity, "ok", started, now, result.requests,
                 result.failed_requests, len(result.records), len(rows), rejected, max(dates))
