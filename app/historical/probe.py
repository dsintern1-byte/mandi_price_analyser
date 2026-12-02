"""Verify the endpoints and the real availability of historical records BEFORE collecting.

Makes a small number of real requests, writes nothing to the price CSVs, and reports only what the
servers actually returned. Rows are counted only when their date, state and commodity match the
request.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import requests

from .client import ApiError, AuthError, HistClient
from .commodities import HistCommodity
from .settings import HistSettings
from .validate import validate_row


def sample_dates(today: date, start: date) -> list[date]:
    """Mid-month weekdays in Feb and Aug of each year in range, so every year is tested twice."""
    out = []
    for year in range(start.year, today.year + 1):
        for month in (2, 8):
            d = date(year, month, 14)
            while d.weekday() >= 5:
                d += timedelta(days=1)
            if start <= d < today:
                out.append(d)
    return out


def verified_rows(cfg: HistSettings, commodity: HistCommodity, day: date, records: list[dict]) -> int:
    return sum(1 for r in records
               if validate_row(r, state=cfg.state, expected_commodity=commodity, expected_date=day).ok)


def run_probe(cfg: HistSettings, client: HistClient, commodities: tuple[HistCommodity, ...], today: date,
              mirror_session: requests.Session | None = None, check_mirror: bool = True, out=print) -> dict:
    report: dict = {"checked_on": today.isoformat(), "resource_id": cfg.resource_id, "base_url": cfg.base_url}

    # ---- 1. key + connectivity ------------------------------------------------------------
    out(f"[1] data.gov.in resource {cfg.resource_id}")
    if not cfg.api_key:
        out("    FAIL: DATA_GOV_API_KEY is not set (free key: data.gov.in > My Account).")
        report["connectivity"] = "no_api_key"
        return _finish(cfg, report, out)
    try:
        client.probe_one(commodities[0].api_names[0], None, limit=1, retries=1)
        out("    OK: the host answered with a valid JSON payload.")
        report["connectivity"] = "ok"
    except AuthError as exc:
        out(f"    FAIL: {exc}")
        report["connectivity"] = "auth_error"
        return _finish(cfg, report, out)
    except ApiError as exc:
        out(f"    FAIL: {str(exc)[:220]}")
        out("    data.gov.in is reported to refuse connections from outside India and to change hosts "
            "occasionally. Run this from an Indian network, and check HIST_BASE_URL.")
        report["connectivity"] = f"unreachable: {exc}"
        return _finish(cfg, report, out)

    # ---- 2. filter spelling ------------------------------------------------------------------
    recent = [today - timedelta(days=i) for i in range(1, 8)]
    style, evidence = client.detect_style(commodities[0], recent)
    out(f"[2] date-filter spelling: {style}")
    for line in evidence:
        out(f"      {line}")
    report["filter_style"], report["filter_evidence"] = list(style), evidence

    # ---- 3. historical availability ---------------------------------------------------------
    out("[3] historical availability (verified rows = right state, commodity and date)")
    results, by_year = [], {}
    for day in sample_dates(today, cfg.start_date):
        for c in commodities:
            try:
                got = client.fetch_day(c, day)
                n, note = verified_rows(cfg, c, day, got.records), ""
            except ApiError as exc:
                n, note = None, str(exc)
            results.append({"date": day.isoformat(), "commodity": c.name, "verified_rows": n, "error": note})
            out(f"      {day}  {c.name:<6} " + (f"{n} rows" if n is not None else f"ERROR {note}"))
            if n is not None:
                by_year.setdefault(day.year, []).append(n)
    report["samples"] = results
    report["years"] = {str(y): ("RECORDS FOUND" if any(v) else "NO RECORDS IN SAMPLES")
                       for y, v in sorted(by_year.items())}
    out("    per year: " + (", ".join(f"{y}: {v}" for y, v in report["years"].items()) or "no successful samples"))

    # ---- 4. the mirror's documented 30-day limit --------------------------------------------
    if check_mirror:
        report["mirror"] = _probe_mirror(cfg, today, mirror_session or requests.Session(), out)
    return _finish(cfg, report, out)


def _probe_mirror(cfg: HistSettings, today: date, session, out) -> dict:
    out(f"[4] mirror {cfg.mirror_url} (documented: `date` must be within the last 30 days)")
    res = {}
    for label, day in (("recent", today - timedelta(days=3)), ("60 days ago", today - timedelta(days=60)),
                       ("2025-06-16", date(2025, 6, 16))):
        try:
            r = session.get(cfg.mirror_url, params={"state": cfg.state, "commodity": "Wheat",
                                                    "date": day.isoformat(), "limit": 5}, timeout=20)
            try:
                body = r.json()
            except ValueError:
                body = {}
            n = len(body.get("data", [])) if isinstance(body.get("data"), list) else 0
            err = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
            res[label] = {"date": day.isoformat(), "http": r.status_code, "rows": n, "error": err}
            out(f"      {label:<12} {day}: HTTP {r.status_code}, rows={n}" + (f", error={err}" if err else ""))
        except requests.exceptions.RequestException as exc:
            res[label] = {"date": day.isoformat(), "error": str(exc)[:200]}
            out(f"      {label:<12} {day}: request failed ({str(exc)[:120]})")
    return res


def _finish(cfg: HistSettings, report: dict, out) -> dict:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.state_dir / "probe_report.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    out(f"\nProbe report saved to {path}")
    return report
