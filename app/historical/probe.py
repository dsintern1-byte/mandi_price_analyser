"""Verify the endpoints and the real availability of historical records BEFORE collecting.

Two sources are tested, each in its own isolated section:

  * data.gov.in "Variety-wise Daily Market Prices" (the history source)
  * api.dharun.dev mirror (live feed; documented to keep only the last 30 days)

A failure, crash or missing key in one section can never stop the other from running. Every request
reports its real HTTP status, response time, error text and record counts. A source is marked
WORKING only when it returned at least one VALID mandi price record (right state, a supported
commodity, parseable date, positive prices in a plausible range). HTTP 200 alone is never enough.

Nothing here writes to the price CSVs; only state/probe_report.json is written.
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

import requests

from .client import ApiError, AuthError, HistClient, redact
from .commodities import HistCommodity
from .settings import HistSettings
from .validate import normalize_keys, parse_date, validate_row

WORKING, NOT_WORKING, NOT_TESTED = "WORKING", "NOT_WORKING", "NOT_TESTED"
MIRROR_LIMIT_DAYS = 30


# ----------------------------------------------------------------------------------- helpers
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


def valid_record_count(cfg: HistSettings, records, commodity: HistCommodity | None = None,
                       day: date | None = None) -> int:
    """Rows that pass the same validation the collector uses."""
    if not isinstance(records, list):
        return 0
    return sum(1 for r in records
               if validate_row(r, state=cfg.state, expected_commodity=commodity, expected_date=day).ok)


def _timed_get(session, url: str, params: dict, timeout) -> dict:
    """One real GET. Never raises: returns http status, seconds, error and the parsed JSON body."""
    started = time.monotonic()
    res = {"http": None, "seconds": None, "error": None, "body": None}
    try:
        resp = session.get(url, params=params, timeout=timeout)
        res["http"] = resp.status_code
        try:
            res["body"] = resp.json()
        except ValueError:
            res["error"] = "response body was not valid JSON"
    except requests.exceptions.Timeout:
        res["error"] = "timed out"
    except requests.exceptions.RequestException as exc:
        res["error"] = f"request failed: {redact(exc)[:200]}"
    except Exception as exc:  # a broken fake/session must not escape either
        res["error"] = f"{type(exc).__name__}: {redact(exc)[:200]}"
    res["seconds"] = round(time.monotonic() - started, 3)
    return res


def _fmt(res: dict) -> str:
    http = res.get("http")
    return f"HTTP {http if http is not None else 'n/a'} in {res.get('seconds')}s"


def _status_ok(http) -> bool:
    return isinstance(http, int) and 200 <= http < 300


# ----------------------------------------------------------------------------------- data.gov.in
def probe_datagov(cfg: HistSettings, client: HistClient, commodities: tuple[HistCommodity, ...],
                  today: date, out=print) -> dict:
    rep: dict = {"source": "data.gov.in", "resource_id": cfg.resource_id, "base_url": cfg.base_url,
                 "status": NOT_WORKING, "reason": "", "connectivity": None}
    out(f"[A] data.gov.in Variety-wise Daily Market Prices  (resource {cfg.resource_id})")

    if not cfg.api_key:
        rep.update(status=NOT_TESTED, connectivity="no_api_key",
                   reason="DATA_GOV_API_KEY is not set (free key: data.gov.in > My Account)")
        out(f"    NOT TESTED: {rep['reason']}")
        return rep

    commodity = commodities[0]
    api_name = commodity.api_names[0]

    # ---- A0. is the host reachable at all? (no filters, one row) ---------------------------------
    timeout = (cfg.connect_timeout, cfg.read_timeout)
    raw = _timed_get(client.session, client.url, client._params({}, 0, 1), timeout)
    raw_body = raw["body"] if isinstance(raw["body"], dict) else {}
    raw_ok = raw["error"] is None and _status_ok(raw["http"]) and isinstance(raw_body.get("records"), list)
    rep["host_check"] = {"http": raw["http"], "seconds": raw["seconds"], "error": raw["error"] and redact(raw["error"]),
                         "records_returned": len(raw_body["records"]) if raw_ok else None,
                         "total_in_resource": raw_body.get("total")}
    out(f"    host check (no filters): {_fmt(raw)}"
        + (f", records returned={len(raw_body['records'])}, total in resource={raw_body.get('total')}" if raw_ok
           else f", ERROR {redact(raw['error'] or 'HTTP ' + str(raw['http']))}"))

    # ---- A1. filtered request: reachability + response shape, with real status/time/count --------
    recent = [today - timedelta(days=i) for i in range(1, 8)]
    params = client._params(client._filters(api_name, None), 0, 5)
    res = _timed_get(client.session, client.url, params, timeout)
    body = res["body"] if isinstance(res["body"], dict) else {}
    records = body.get("records") if isinstance(body.get("records"), list) else None
    err = res["error"]
    if err is None and res["http"] in (401, 403):
        err = f"access denied (HTTP {res['http']}); check DATA_GOV_API_KEY"
        rep["connectivity"] = "auth_error"
    elif err is None and not _status_ok(res["http"]):
        err = f"server returned HTTP {res['http']}"
    elif err is None and records is None:
        err = f"unexpected response shape (top-level keys: {sorted(body)[:6]})"
    if err and rep["connectivity"] is None:
        rep["connectivity"] = f"unreachable: {err}"
    rep["endpoint_request"] = {"http": res["http"], "seconds": res["seconds"], "error": err and redact(err),
                               "records_returned": None if records is None else len(records),
                               "total_reported": body.get("total")}
    out(f"    endpoint check ({api_name}, no date): {_fmt(res)}"
        + (f", ERROR {redact(err)}" if err else f", records returned={len(records)}, total={body.get('total')}"))
    if err:
        rep["reason"] = redact(err)
        if raw_ok and rep["connectivity"] != "auth_error":
            rep["reason"] = f"host answers unfiltered requests but the filtered request failed: {redact(err)}"
            out("    The host is reachable but filtered queries fail. Try `python -m scripts.diagnose_datagov`, "
                "and check HIST_USER_AGENT.")
        elif rep["connectivity"] != "auth_error":
            out("    data.gov.in is reported to refuse connections from outside India and to change hosts "
                "occasionally. Run this from an Indian network, and check HIST_BASE_URL / HIST_RESOURCE_ID.")
        return rep
    rep["connectivity"] = "ok"

    # ---- A2. is this really the Variety-wise resource? (metadata + fields) ----------------------
    fields = [f.get("id") if isinstance(f, dict) else f for f in (body.get("field") or [])]
    fields = [str(f) for f in fields if f]
    title = str(body.get("title") or body.get("index_name") or "")
    sample_keys = sorted(records[0]) if records and isinstance(records[0], dict) else []
    names = {str(k).lower() for k in (fields or sample_keys)}
    has_variety = "variety" in names
    required = {"state", "district", "market", "commodity", "arrival_date", "min_price", "max_price", "modal_price"}
    missing = sorted(required - {n.replace("_x0020_", "_") for n in names})
    rep["endpoint_check"] = {"title": title or None, "fields": fields or sample_keys, "has_variety_field": has_variety,
                             "missing_expected_fields": missing}
    out(f"    resource title: {title or '(not reported)'}")
    out(f"    fields: {', '.join(fields or sample_keys) or '(none reported)'}")
    out("    Variety field present: " + ("YES" if has_variety else "NO (this may not be the Variety-wise resource)")
        + (f"; missing expected fields: {', '.join(missing)}" if missing else ""))

    # ---- A3. which filter spelling does the server honour? --------------------------------------
    try:
        style, evidence = client.detect_style(commodity, recent)
    except Exception as exc:  # noqa: BLE001 - isolate: a filter-probe crash must not hide the rest
        style, evidence = client.style, [f"filter detection failed: {redact(exc)[:160]}"]
    rep["filter_style"], rep["filter_evidence"] = list(style), evidence
    confirmed = any("confirmed" in e for e in evidence)
    out(f"[A3] filter spelling (State / Commodity / Arrival_Date): {style} "
        + ("(confirmed with matching rows)" if confirmed else "(NOT confirmed)"))
    for line in evidence:
        out(f"      {line}")

    # ---- A4. historical availability, with status/time/count per request ------------------------
    out("[A4] historical availability (valid rows = right state, commodity and date, sane prices)")
    samples, by_year = [], {}
    for day in sample_dates(today, cfg.start_date):
        for c in commodities:
            started = time.monotonic()
            n, note, status = None, "", None
            try:
                got = client.fetch_day(c, day)
                n = verified_rows(cfg, c, day, got.records)
                if got.records and n == 0:
                    note = f"{len(got.records)} rows returned but none valid"
            except ApiError as exc:
                note = redact(exc)
            except Exception as exc:  # noqa: BLE001
                note = f"{type(exc).__name__}: {redact(exc)[:160]}"
            status = client.last_status
            secs = round(time.monotonic() - started, 3)
            samples.append({"date": day.isoformat(), "commodity": c.name, "http": status, "seconds": secs,
                            "verified_rows": n, "error": note})
            out(f"      {day}  {c.name:<6} " + (f"{n} valid rows" if n is not None else "ERROR")
                + f"  [last HTTP {status if status is not None else 'n/a'}, {secs}s]" + (f"  {note}" if note else ""))
            if n is not None:
                by_year.setdefault(day.year, []).append(n)
    rep["samples"] = samples
    rep["years"] = {str(y): ("RECORDS FOUND" if any(v) else "NO RECORDS IN SAMPLES") for y, v in sorted(by_year.items())}
    out("    per year: " + (", ".join(f"{y}: {v}" for y, v in rep["years"].items()) or "no successful samples"))

    total_valid = sum(s["verified_rows"] or 0 for s in samples)
    older = [s for s in samples if s["verified_rows"] and s["date"] < (today - timedelta(days=MIRROR_LIMIT_DAYS)).isoformat()]
    rep["valid_records_total"] = total_valid
    rep["historical_beyond_30_days"] = bool(older)
    if total_valid > 0:
        rep.update(status=WORKING, reason=f"{total_valid} valid mandi price rows across {len(samples)} sampled day(s)")
    else:
        rep["reason"] = ("endpoint answered but no valid mandi price records were returned for any sampled day"
                         if samples else "no historical sample dates fell inside the configured window")
    out(f"    => data.gov.in: {rep['status']} ({rep['reason']})")
    return rep


# ----------------------------------------------------------------------------------- Dharun mirror
def probe_dharun(cfg: HistSettings, today: date, session=None, commodity: HistCommodity | None = None,
                 out=print) -> dict:
    session = session or requests.Session()
    name = commodity.name if commodity else "Wheat"
    rep: dict = {"source": "api.dharun.dev", "url": cfg.mirror_url, "status": NOT_WORKING, "reason": "",
                 "documented_limit_days": MIRROR_LIMIT_DAYS, "checks": {}}
    out(f"[B] Dharun mirror {cfg.mirror_url}  (documented: `date` must be within the last {MIRROR_LIMIT_DAYS} days)")

    cases = (("recent", today - timedelta(days=3)),
             ("60 days ago", today - timedelta(days=60)),
             ("2025-06-16", date(2025, 6, 16)))
    for label, day in cases:
        res = _timed_get(session, cfg.mirror_url,
                         {"state": cfg.state, "commodity": name, "date": day.isoformat(), "limit": 5}, 20)
        body = res["body"] if isinstance(res["body"], dict) else {}
        data = body.get("data") if isinstance(body.get("data"), list) else None
        api_err = body.get("error")
        api_err = api_err.get("message") if isinstance(api_err, dict) else (api_err if isinstance(api_err, str) else None)
        err = res["error"] or api_err
        if err is None and not _status_ok(res["http"]):
            err = f"server returned HTTP {res['http']}"
        if err is None and data is None:
            err = f"unexpected response shape (top-level keys: {sorted(body)[:6]})"
        rows = len(data) if data else 0
        valid = valid_record_count(cfg, data, commodity, None) if data else 0
        # right date only: mirror rows for a different date would not prove history
        valid_on_day = sum(1 for r in (data or []) if isinstance(r, dict)
                           and parse_date(normalize_keys(r).get("date")) == day
                           and validate_row(r, state=cfg.state, expected_commodity=commodity, expected_date=day).ok)
        rep["checks"][label] = {"date": day.isoformat(), "http": res["http"], "seconds": res["seconds"],
                                "records": rows, "valid_records": valid, "valid_for_requested_date": valid_on_day,
                                "error": err and redact(err)}
        out(f"      {label:<12} {day}: {_fmt(res)}, records={rows}, valid={valid}, valid for that date={valid_on_day}"
            + (f", error={redact(err)}" if err else ""))

    rc, r60, r_old = rep["checks"]["recent"], rep["checks"]["60 days ago"], rep["checks"]["2025-06-16"]
    if rc["valid_records"] > 0:
        rep.update(status=WORKING, reason=f"live feed returned {rc['valid_records']} valid mandi price rows for a recent date")
    else:
        rep["reason"] = rc["error"] or "recent date returned no valid mandi price records"

    old_valid = r60["valid_for_requested_date"] + r_old["valid_for_requested_date"]
    if rc["valid_records"] == 0:
        limit = "UNCONFIRMED (the recent-date request itself failed, so the limit could not be compared)"
    elif old_valid == 0:
        limit = f"CONFIRMED: recent dates work, dates older than {MIRROR_LIMIT_DAYS} days return no valid records"
    else:
        limit = f"NOT CONFIRMED: the mirror returned {old_valid} valid rows for old dates; re-check its documentation"
    rep["limit_30_days"] = limit
    out(f"    30-day limit: {limit}")
    out(f"    => Dharun: {rep['status']} ({rep['reason']}). Even when WORKING it is a LIVE/last-{MIRROR_LIMIT_DAYS}-days "
        "source only and must NOT be used for historical collection.")
    return rep


# ----------------------------------------------------------------------------------- orchestration
def _isolated(fn, label: str, out) -> dict:
    """Run one source's probe; whatever happens inside, return a report instead of raising."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {redact(exc)[:200]}"
        out(f"    {label}: probe crashed ({msg}); the other source is still tested.")
        return {"source": label, "status": NOT_WORKING, "reason": f"probe crashed: {msg}"}


def run_probe(cfg: HistSettings, client: HistClient, commodities: tuple[HistCommodity, ...], today: date,
              mirror_session: requests.Session | None = None, check_mirror: bool = True, out=print,
              check_datagov: bool = True) -> dict:
    report: dict = {"checked_on": today.isoformat(), "resource_id": cfg.resource_id, "base_url": cfg.base_url}

    if check_datagov:
        dg = _isolated(lambda: probe_datagov(cfg, client, commodities, today, out), "data.gov.in", out)
    else:
        dg = {"source": "data.gov.in", "status": NOT_TESTED, "reason": "skipped by request"}
    report["datagov"] = dg
    # keys kept for existing callers / the saved report
    report["connectivity"] = dg.get("connectivity") or ("ok" if dg.get("status") == WORKING else dg.get("reason"))
    for key in ("filter_style", "filter_evidence", "samples", "years"):
        if key in dg:
            report[key] = dg[key]

    if check_mirror:
        dh = _isolated(lambda: probe_dharun(cfg, today, mirror_session, commodities[0] if commodities else None, out),
                       "api.dharun.dev", out)
    else:
        dh = {"source": "api.dharun.dev", "status": NOT_TESTED, "reason": "skipped by request"}
    report["dharun"] = dh
    report["mirror"] = dh.get("checks", {})

    out("\nSUMMARY")
    out(f"  data.gov.in    : {dg['status']:<11} {dg.get('reason', '')}")
    out(f"  api.dharun.dev : {dh['status']:<11} {dh.get('reason', '')}")
    if dh.get("limit_30_days"):
        out(f"  Dharun history : only the last {MIRROR_LIMIT_DAYS} days; {dh['limit_30_days']}")
    return _finish(cfg, report, out)


def _finish(cfg: HistSettings, report: dict, out) -> dict:
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        path = cfg.state_dir / "probe_report.json"
        path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        out(f"\nProbe report saved to {path}")
    except OSError as exc:
        out(f"\nCould not save the probe report ({exc}).")
    return report
