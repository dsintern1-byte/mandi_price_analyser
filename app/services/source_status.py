"""Source availability, last successful fetch, failed requests and freshness for the dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..commodities import COMMODITY_NAMES, label_for
from ..models import MandiPrice, PriceVerification, RecordSource, SourceFetchLog
from ..sources.base import VERIFICATION, Source
from ..sources.http import redact
from . import analytics


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def _hours_since(dt: datetime | None, now: datetime) -> float | None:
    return None if dt is None else max(0.0, (now - dt).total_seconds() / 3600)


def _health(source_is_usable: bool, disabled: bool, latest_statuses: set[str]) -> str:
    if disabled:
        return "off"
    if not source_is_usable:
        return "not_configured"
    if not latest_statuses:
        return "never_run"
    has_ok, has_failed = "ok" in latest_statuses, "failed" in latest_statuses
    if has_ok and not has_failed:
        return "ok"
    if has_ok:
        return "degraded"
    if has_failed:
        return "down"
    return "no_data"


def _consecutive_failed_runs(logs: list[SourceFetchLog]) -> int:
    runs: dict = {}
    for lg in logs:  # newest first
        runs.setdefault(lg.run_id, set()).add(lg.status)
    count = 0
    for statuses in runs.values():
        if "ok" not in statuses and "failed" in statuses:
            count += 1
        else:
            break
    return count


def source_status(db: Session, sources: list[Source], interval_hours: int,
                  now: datetime | None = None, today: date | None = None) -> dict:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    today = today or now.date()
    since_24h = now - timedelta(hours=24)

    # records + latest price date, per source and per source x commodity (from RecordSource)
    per_src = {s: (n, d) for s, n, d in db.execute(
        select(RecordSource.source, func.count(RecordSource.id), func.max(MandiPrice.price_date))
        .join(MandiPrice, MandiPrice.id == RecordSource.price_id).group_by(RecordSource.source))}
    per_src_com = {(s, c): (n, d) for s, c, n, d in db.execute(
        select(RecordSource.source, MandiPrice.commodity, func.count(RecordSource.id),
               func.max(MandiPrice.price_date))
        .join(MandiPrice, MandiPrice.id == RecordSource.price_id)
        .group_by(RecordSource.source, MandiPrice.commodity))}

    out_sources = []
    for src in sources:
        usable, why = src.configured()
        disabled = (not usable) and ("disabled" in why or why.startswith("off"))
        logs = list(db.execute(
            select(SourceFetchLog).where(SourceFetchLog.source == src.name)
            .order_by(SourceFetchLog.id.desc()).limit(200)).scalars())
        price_logs = [l for l in logs if l.commodity != "(site)"]
        site_logs = [l for l in logs if l.commodity == "(site)"]

        last_run_id = price_logs[0].run_id if price_logs else None
        latest_statuses = {l.status for l in price_logs if l.run_id == last_run_id}
        # verification sources that are only probed: judge them by the site probe
        if src.role == VERIFICATION and not price_logs and site_logs:
            latest_statuses = {site_logs[0].status}
        last_ok = next((l for l in price_logs if l.status == "ok"), None)
        last_fail = next((l for l in price_logs if l.status == "failed"), None)
        last_attempt = next((l for l in logs if l.status in ("ok", "failed", "empty")), None)
        recent = [l for l in logs if l.finished_at >= since_24h]
        n_rec, latest_date = per_src.get(src.name, (0, None))

        commodities = {}
        for c in COMMODITY_NAMES:
            cl = [l for l in price_logs if l.commodity == c]
            ok = next((l for l in cl if l.status == "ok"), None)
            nc, dc = per_src_com.get((src.name, c), (0, None))
            commodities[c] = {
                "label": label_for(c),
                "status": cl[0].status if cl else "never_run",
                "last_attempt_at": _iso(cl[0].finished_at) if cl else None,
                "last_success_at": _iso(ok.finished_at) if ok else None,
                "latest_price_date": dc.isoformat() if dc else None,
                "records": int(nc or 0),
                "last_error": redact(cl[0].error_message) if cl and cl[0].error_message else None,
            }

        hrs = _hours_since(last_ok.finished_at if last_ok else None, now)
        item = {
            "name": src.name, "label": src.label, "role": src.role, "priority": src.priority,
            "configured": usable, "note": why or None, "disabled": disabled,
            "health": _health(usable, disabled, latest_statuses),
            "last_attempt_at": _iso(last_attempt.finished_at) if last_attempt else None,
            "last_success_at": _iso(last_ok.finished_at) if last_ok else None,
            "hours_since_success": round(hrs, 1) if hrs is not None else None,
            "freshness": analytics.freshness_status(hrs, interval_hours) if src.role != VERIFICATION or last_ok else "never",
            "last_error": redact(last_fail.error_message) if last_fail and last_fail.error_message else None,
            "last_error_at": _iso(last_fail.finished_at) if last_fail else None,
            "consecutive_failed_runs": _consecutive_failed_runs(price_logs),
            "requests_24h": int(sum(l.requests for l in recent)),
            "failed_requests_24h": int(sum(l.failed_requests for l in recent)),
            "records_total": int(n_rec or 0),
            "latest_price_date": latest_date.isoformat() if latest_date else None,
            "data_age_days": (today - latest_date).days if latest_date else None,
            "commodities": commodities,
        }
        if site_logs:
            item["site_reachable"] = site_logs[0].status == "ok"
            item["site_checked_at"] = _iso(site_logs[0].finished_at)
            item["site_detail"] = redact(site_logs[0].error_message) if site_logs[0].error_message else None
        out_sources.append(item)

    # ---- verification summary (latest result per commodity) --------------------------------
    verification = []
    for v in (s for s in sources if s.role == VERIFICATION):
        rows = []
        for c in COMMODITY_NAMES:
            pv = db.execute(select(PriceVerification).where(
                PriceVerification.source == v.name, PriceVerification.commodity == c)
                .order_by(PriceVerification.id.desc()).limit(1)).scalar_one_or_none()
            rows.append({"commodity": c, "label": label_for(c),
                         "checked_at": _iso(pv.checked_at) if pv else None,
                         "compared": pv.compared if pv else None, "matched": pv.matched if pv else None,
                         "discrepancies": pv.discrepancies if pv else None,
                         "unmatched": pv.unmatched if pv else None,
                         "sample": pv.sample if pv else None})
        verification.append({"source": v.name, "rows": rows})

    # ---- stored history (the fallback) + overall state -------------------------------------
    total, first_d, last_d = db.execute(
        select(func.count(MandiPrice.id), func.min(MandiPrice.price_date), func.max(MandiPrice.price_date))).one()
    tracked = db.scalar(select(func.count(func.distinct(RecordSource.price_id)))) or 0
    price_items = [s for s in out_sources if s["role"] != VERIFICATION and s["configured"]]
    last_success_times = [s["hours_since_success"] for s in price_items if s["hours_since_success"] is not None]
    best_hours = min(last_success_times) if last_success_times else None
    fresh = analytics.freshness_status(best_hours, interval_hours)
    any_bad = any(s["health"] in ("down", "degraded") for s in price_items)
    if not price_items:
        overall, message = "down", "No price source is configured. Set DATA_GOV_API_KEY (see README)."
    elif fresh == "fresh":
        overall = "degraded" if any_bad else "healthy"
        message = ("Live data is current, but at least one source is failing." if any_bad
                   else "All configured sources are working and data is current.")
    elif fresh == "delayed":
        overall, message = "degraded", "No source has succeeded recently; data may be a little behind."
    else:
        overall = "down"
        message = "No live source has succeeded for a long time; showing stored history."
    return {
        "generated_at": _iso(now), "interval_hours": interval_hours,
        "overall": overall, "message": message, "freshness": fresh,
        "last_success_hours": round(best_hours, 1) if best_hours is not None else None,
        "sources": out_sources, "verification": verification,
        "fallback": {
            "name": "Stored history (MySQL)", "records": int(total or 0),
            "first_price_date": first_d.isoformat() if first_d else None,
            "latest_price_date": last_d.isoformat() if last_d else None,
            "data_age_days": (today - last_d).days if last_d else None,
            "untracked_records": max(0, int(total or 0) - int(tracked)),
            "serving_from_history": overall in ("down", "degraded") and bool(total),
            "note": "Existing records are never deleted; when live sources fail the dashboard "
                    "keeps showing these.",
        },
        "commodities": [{"name": c, "label": label_for(c)} for c in COMMODITY_NAMES],
    }
