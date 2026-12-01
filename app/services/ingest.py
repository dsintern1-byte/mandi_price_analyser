"""Fetch -> validate -> de-duplicate -> upsert into MySQL, with a fetch_logs audit row."""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal

from sqlalchemy import func, select

from ..commodities import COMMODITY_NAMES
from ..config import settings
from ..database import SessionLocal
from ..models import FetchLog, MandiPrice, RecordSource, SourceFetchLog
from ..sources.base import ApiError, Source, SourceAuthError, SourceResult, TransientError
from ..sources.http import redact
from ..sources.registry import build_sources, price_sources, verification_sources
from . import verify
from .validation import validate_record

logger = logging.getLogger(__name__)

COMMODITIES = COMMODITY_NAMES  # Wheat, Mustard, Bajra, Soybean, Gram (see app/commodities.py)
PRICE_FIELDS = ("min_price", "max_price", "modal_price")
CHUNK = 500
MAX_REJECT_SAMPLES = 5
# Rows stored before source tracking existed have no RecordSource row. They came from the mirror
# API, so for conflict decisions they rank like the legacy source.
UNTRACKED_PRIORITY = 2

# One refresh at a time per process (scheduler and manual button share this lock).
_refresh_lock = threading.Lock()


def utcnow() -> datetime:
    """Naive UTC, so every timestamp in the DB is UTC regardless of MySQL server timezone."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_refresh_running() -> bool:
    return _refresh_lock.locked()


def _same_price(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return Decimal(str(a)) == Decimal(str(b))


def upsert_prices_detailed(db, rows: list[dict], now: datetime, source: str | None = None,
                           priority: int = 0) -> dict:
    """Insert new rows, update changed prices, record which source reported each row.

    Rules (nothing is ever deleted, nothing is ever replaced by a missing value or a zero):
      * a missing price from the source never overwrites a stored price;
      * a stored missing price may be filled in by any source;
      * when two sources disagree on a stored price, the higher-priority source (lower number)
        wins; a lower-priority source's different price is counted as a conflict and ignored.
    """
    out = {"inserted": 0, "updated": 0, "conflicts": 0, "latest_date": None}
    if not rows:
        return out
    hashes = [r["record_hash"] for r in rows]
    existing: dict[str, MandiPrice] = {}
    for i in range(0, len(hashes), CHUNK):
        stmt = select(MandiPrice).where(MandiPrice.record_hash.in_(hashes[i:i + CHUNK]))
        for obj in db.execute(stmt).scalars():
            existing[obj.record_hash] = obj

    owner: dict[int, int] = {}
    if source is not None and existing:
        ids = [o.id for o in existing.values()]
        for i in range(0, len(ids), CHUNK):
            q = (select(RecordSource.price_id, func.min(RecordSource.priority))
                 .where(RecordSource.price_id.in_(ids[i:i + CHUNK])).group_by(RecordSource.price_id))
            owner.update({pid: pri for pid, pri in db.execute(q)})

    touched: list[MandiPrice] = []
    for row in rows:
        out["latest_date"] = max(filter(None, [out["latest_date"], row["price_date"]]))
        obj = existing.get(row["record_hash"])
        if obj is None:
            obj = MandiPrice(**row, fetched_at=now, updated_at=now)
            db.add(obj)
            out["inserted"] += 1
            touched.append(obj)
            continue
        touched.append(obj)
        rank = owner.get(obj.id, UNTRACKED_PRIORITY)
        may_overwrite = source is None or priority <= rank
        changed = conflict = False
        for f in PRICE_FIELDS:
            new, cur = row[f], getattr(obj, f)
            if new is None or _same_price(cur, new):
                continue                      # never replace a stored price with "missing"
            if cur is None or may_overwrite:  # fill a gap, or the better source wins
                setattr(obj, f, new)
                changed = True
            else:
                conflict = True
        if changed:
            obj.updated_at = now
            out["updated"] += 1
        if conflict:
            out["conflicts"] += 1

    if source is not None:
        db.flush()  # new rows get their ids
        ids = [o.id for o in touched]
        have: dict[int, RecordSource] = {}
        for i in range(0, len(ids), CHUNK):
            q = select(RecordSource).where(RecordSource.source == source,
                                           RecordSource.price_id.in_(ids[i:i + CHUNK]))
            have.update({rs.price_id: rs for rs in db.execute(q).scalars()})
        for obj in touched:
            rs = have.get(obj.id)
            if rs is None:
                db.add(RecordSource(price_id=obj.id, source=source, priority=priority,
                                    first_seen_at=now, last_seen_at=now))
            else:
                rs.last_seen_at = now
        db.flush()  # so a later source in the same refresh sees this attribution (priority checks)
    return out


def upsert_prices(db, rows: list[dict], now: datetime) -> tuple[int, int]:
    """Backwards-compatible wrapper: (inserted, updated)."""
    out = upsert_prices_detailed(db, rows, now)
    return out["inserted"], out["updated"]


def log_to_dict(log: FetchLog) -> dict:
    def iso(dt):
        return dt.isoformat() + "Z" if dt else None
    return {
        "id": log.id, "trigger": log.trigger_source, "status": log.status,
        "records_fetched": log.records_fetched, "records_inserted": log.records_inserted,
        "records_updated": log.records_updated, "records_rejected": log.records_rejected,
        "error_message": log.error_message,
        "started_at": iso(log.started_at), "finished_at": iso(log.finished_at),
    }


def run_refresh(trigger: str = "manual", client=None, session_factory=SessionLocal,
                sources: list[Source] | None = None) -> dict | None:
    """Run one refresh. Returns the fetch-log dict, or None if one is already running.

    `client` (legacy-style object with fetch(state, commodity)) restricts the run to that one
    client; `sources` supplies an explicit source list. With neither, sources come from settings.
    """
    if not _refresh_lock.acquire(blocking=False):
        logger.warning("Refresh (%s) skipped: another refresh is already running", trigger)
        return None
    try:
        return _run(trigger, sources if sources is not None else build_sources(client), session_factory)
    finally:
        _refresh_lock.release()


class _Collected:
    """What one source contributed for one commodity."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.fetched = 0
        self.rejected = 0
        self.requests = 0
        self.failed_requests = 0
        self.pages = 0
        self.samples: list[str] = []
        self.notes: list[str] = []
        self.api_failed = False      # the source errored and gave nothing usable
        self.unavailable = False     # the source answered, but had nothing for this commodity
        self.error: str | None = None
        self.hard_failure = False    # source-wide problem (down / key rejected): trips the breaker


def _collect(source: Source, commodity: str) -> _Collected:
    """Ask one source for one commodity, trying each spelling until valid rows come back.

    Rows must be Rajasthan rows for exactly this commodity; anything else is rejected, so a
    misbehaving source can never mix crops or states into the data.
    """
    out = _Collected()
    last_error: ApiError | None = None
    for api_name in source.api_names(commodity):
        try:
            result: SourceResult = source.fetch(settings.target_state, api_name)
        except SourceAuthError as exc:
            last_error, out.hard_failure = exc, True
            out.failed_requests += 1
            logger.error("[%s] %s: %s", source.name, commodity, redact(exc))
            break
        except TransientError as exc:
            last_error, out.hard_failure = exc, True
            out.failed_requests += 1
            logger.error("[%s] %s (as '%s') is unreachable: %s", source.name, commodity, api_name, redact(exc))
            break
        except ApiError as exc:
            last_error = exc
            out.failed_requests += 1
            logger.error("[%s] API failure for %s (as '%s'): %s", source.name, commodity, api_name, redact(exc))
            continue
        out.requests += result.requests
        out.failed_requests += result.failed_requests
        out.pages += result.pages
        out.notes.extend(f"{source.name}: {w}" for w in result.warnings)
        if not result.records:
            continue
        out.fetched += len(result.records)
        got = 0
        for raw in result.records:
            row, reason = validate_record(raw, expected_state=settings.target_state,
                                          expected_commodity=commodity)
            if row is None:
                out.rejected += 1
                if len(out.samples) < MAX_REJECT_SAMPLES:
                    out.samples.append(f"{commodity}: {reason}")
            else:
                out.rows[row["record_hash"]] = row  # same key twice in one batch -> last wins
                got += 1
        if got:
            return out
        out.notes.append(f"{source.name}: {commodity}: '{api_name}' returned {len(result.records)} record(s) but none were valid")

    if last_error is not None:
        # At least one request failed and nothing usable came back, so "no data" cannot be told
        # apart from an outage: report a failure rather than hiding it.
        out.api_failed = True
        out.error = redact(last_error)   # API keys must never reach the DB, logs or the UI
        out.notes.append(f"{source.name}: {commodity}: API failure - {redact(last_error)}")
    elif out.fetched == 0:
        out.unavailable = True
        out.notes.append(f"{source.name}: {commodity}: no records published right now")
    else:
        out.api_failed = True  # data arrived but all of it was unusable
        out.error = "all records were rejected by validation"
    return out


class _Breaker:
    """Skip a source for the rest of the run after N consecutive hard failures."""

    def __init__(self, trip_after: int):
        self.trip_after, self.streak, self.tripped = max(1, trip_after), 0, False

    def record(self, hard_failure: bool) -> None:
        self.streak = self.streak + 1 if hard_failure else 0
        if self.streak >= self.trip_after:
            self.tripped = True


def _source_log(db, run_id, source: str, commodity: str, status: str, started, finished,
                got: _Collected | None = None, stats: dict | None = None, error: str | None = None):
    stats = stats or {}
    db.add(SourceFetchLog(
        run_id=run_id, source=source, commodity=commodity, status=status,
        requests=got.requests if got else 0, failed_requests=got.failed_requests if got else 0,
        pages=got.pages if got else 0,
        records_fetched=(getattr(got, "fetched", len(getattr(got, "records", []))) if got else 0),
        records_valid=(len(getattr(got, "rows", getattr(got, "records", []))) if got else 0),
        records_rejected=stats.get("rejected", getattr(got, "rejected", 0) if got else 0),
        records_inserted=stats.get("inserted", 0), records_updated=stats.get("updated", 0),
        conflicts=stats.get("conflicts", 0), latest_price_date=stats.get("latest_date"),
        error_message=(error or (getattr(got, "error", None) if got else None)), started_at=started, finished_at=finished))


def _run(trigger: str, sources: list[Source], session_factory) -> dict:
    db = session_factory()
    log = FetchLog(trigger_source=trigger, status="running", started_at=utcnow())
    db.add(log)
    db.commit()  # visible immediately as 'running'
    logger.info("Refresh #%s started (%s)", log.id, trigger)

    notes: list[str] = []
    rejected_samples: list[str] = []
    fetched = rejected = failed_commodities = valid_total = inserted = updated = conflicts = 0
    unconfigured_noted: set[str] = set()

    try:
        prices = price_sources(sources)
        for s in sources:
            s.begin_run()
        breakers = {s.name: _Breaker(settings.source_trip_after) for s in prices}

        for commodity in COMMODITIES:
            data_from: str | None = None
            failures = 0
            for src in prices:
                if data_from and not settings.merge_all_sources:
                    break
                usable, why = src.configured()
                if not usable:
                    if src.name not in unconfigured_noted:
                        notes.append(f"{src.name}: skipped ({why})")
                        unconfigured_noted.add(src.name)
                    continue
                started = utcnow()
                if breakers[src.name].tripped:
                    _source_log(db, log.id, src.name, commodity, "skipped", started, started,
                                error="skipped: source failed repeatedly earlier in this refresh")
                    continue

                got = _collect(src, commodity)
                breakers[src.name].record(got.hard_failure)
                notes.extend(got.notes)
                fetched += got.fetched
                rejected += got.rejected
                rejected_samples.extend(got.samples[: max(0, MAX_REJECT_SAMPLES - len(rejected_samples))])

                if got.rows:
                    stats = upsert_prices_detailed(db, list(got.rows.values()), utcnow(),
                                                   source=src.name, priority=src.priority)
                    inserted += stats["inserted"]; updated += stats["updated"]; conflicts += stats["conflicts"]
                    valid_total += len(got.rows)
                    data_from = data_from or src.name
                    _source_log(db, log.id, src.name, commodity, "ok", started, utcnow(), got, stats)
                elif got.api_failed:
                    failures += 1
                    _source_log(db, log.id, src.name, commodity, "failed", started, utcnow(), got)
                else:
                    _source_log(db, log.id, src.name, commodity, "empty", started, utcnow(), got)
            # An empty answer for a crop (off-season, no arrivals today) is normal for five crops:
            # it does not make the refresh 'partial'. Only a commodity that no source could
            # deliver while at least one source errored counts as a failure.
            if data_from is None and failures:
                failed_commodities += 1
            if data_from and failures:
                notes.append(f"{commodity}: served by '{data_from}' after another source failed")

        if rejected_samples:
            notes.append(f"{rejected} rejected row(s), e.g. " + "; ".join(rejected_samples))
        if conflicts:
            notes.append(f"{conflicts} record(s) had a different price from a lower-priority source; kept the higher-priority price")

        if not valid_total:
            status = "failed"
            latest = db.scalar(select(func.max(MandiPrice.price_date)))
            notes.append("No valid records were stored from any live source; the dashboard keeps "
                         "serving stored history" + (f" (latest price date {latest.isoformat()})" if latest else ""))
        elif failed_commodities:
            status = "partial"
        else:
            status = "success"

        # Secondary verification never changes prices and never fails the refresh.
        try:
            verify.run_all(db, verification_sources(sources), log.id, utcnow())
        except Exception:  # noqa: BLE001
            logger.exception("verification step crashed (ignored)")

        log.records_fetched, log.records_inserted = fetched, inserted
        log.records_updated, log.records_rejected = updated, rejected
        log.status = status
        log.error_message = "\n".join(notes)[:5000] or None
        log.finished_at = utcnow()
        db.commit()  # prices, source attribution and logs in one transaction
    except Exception as exc:  # noqa: BLE001 - never let the scheduler thread die
        logger.exception("Refresh #%s crashed", log.id)
        db.rollback()
        log = db.get(FetchLog, log.id)
        log.status = "failed"
        log.error_message = f"Unexpected error: {exc}"[:5000]
        log.finished_at = utcnow()
        db.commit()

    out = log_to_dict(log)
    db.close()
    logger.info("Refresh #%s finished: %s", out["id"], out)
    return out


def insert_historical_prices(db, rows: list[dict], now: datetime, source: str = "legacy",
                            priority: int = 2) -> dict:
    """Insert historical observations only. Existing rows are never updated by backfills."""
    out = {"inserted": 0, "existing": 0}
    if not rows:
        return out
    hashes = list(dict.fromkeys(r["record_hash"] for r in rows))
    existing = set()
    for i in range(0, len(hashes), CHUNK):
        existing.update(db.execute(
            select(MandiPrice.record_hash).where(MandiPrice.record_hash.in_(hashes[i:i + CHUNK]))
        ).scalars())
    for row in rows:
        if row["record_hash"] in existing:
            out["existing"] += 1
            continue
        obj = MandiPrice(**row, fetched_at=now, updated_at=now)
        db.add(obj)
        db.flush()
        db.add(RecordSource(price_id=obj.id, source=source, priority=priority,
                            first_seen_at=now, last_seen_at=now))
        existing.add(row["record_hash"])
        out["inserted"] += 1
    return out


def run_historical_backfill(date_from, date_to, session_factory=SessionLocal, source=None) -> dict:
    """Backfill a date range from the documented date-query legacy mirror (last 30 days).

    This deliberately uses insert-only writes: a historical API response cannot alter a
    previously stored observation. Empty dates remain empty; no values are synthesized.
    """
    from datetime import timedelta
    from ..sources.legacy import LegacySource

    if not _refresh_lock.acquire(blocking=False):
        return {"status": "busy", "error": "Another data collection job is running."}
    db = session_factory()
    now = utcnow()
    log = FetchLog(trigger_source="backfill", status="running", started_at=now)
    db.add(log); db.commit()
    source = source or LegacySource(enabled=True)
    fetched = inserted = existing = rejected = failed = empty_days = 0
    india_today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    errors = []
    try:
        day = date_from
        while day <= date_to:
            for commodity in COMMODITIES:
                started = utcnow(); got = None; rows = []; samples = []
                try:
                    got = source.fetch_for_date(settings.target_state, commodity, day)
                    fetched += len(got.records)
                    for raw in got.records:
                        row, reason = validate_record(raw, expected_state=settings.target_state,
                                                      expected_commodity=commodity, today=india_today)
                        if row is None or row["price_date"] != day:
                            rejected += 1
                            if len(samples) < MAX_REJECT_SAMPLES:
                                samples.append(reason or f"record date did not match requested {day}")
                            continue
                        rows.append(row)
                    stats = insert_historical_prices(db, rows, utcnow(), source=source.name,
                                                     priority=source.priority)
                    inserted += stats["inserted"]; existing += stats["existing"]
                    status = "ok" if rows else "empty"
                    if not rows:
                        empty_days += 1
                    _source_log(db, log.id, source.name, commodity, status, started, utcnow(),
                                got=got, stats={"inserted": stats["inserted"], "valid": len(rows),
                                               "rejected": max(0, len(got.records) - len(rows)),
                                               "latest_date": day if rows else None},
                                error="; ".join(samples) if samples else None)
                    db.commit()  # keep each date/commodity batch durable; do not hold a long transaction
                except Exception as exc:  # continue other dates/commodities after an API failure
                    db.rollback()
                    failed += 1
                    if got is None:
                        got = SourceResult(failed_requests=1)
                    message = redact(exc)
                    errors.append(f"{day} {commodity}: {message}")
                    logger.exception("Historical backfill failed for %s on %s", commodity, day)
                    _source_log(db, log.id, source.name, commodity, "failed", started, utcnow(),
                                got=got, error=message)
                    db.commit()
            day += timedelta(days=1)
        log.records_fetched = fetched
        log.records_inserted = inserted
        log.records_updated = 0
        log.records_rejected = rejected
        log.finished_at = utcnow()
        log.status = "failed" if failed and not fetched else "partial" if failed else "success"
        log.error_message = ("\n".join(errors[:20]) if errors else
                             f"{empty_days} date/commodity combinations returned no published records; no records were fabricated.")
        db.commit()
        logger.info("Historical backfill %s..%s: fetched=%s inserted=%s existing=%s rejected=%s failed=%s",
                    date_from, date_to, fetched, inserted, existing, rejected, failed)
        return {"id": log.id, "status": log.status, "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(), "records_fetched": fetched,
                "records_inserted": inserted, "records_already_stored": existing,
                "records_rejected": rejected, "failed_requests": failed,
                "empty_combinations": empty_days, "error_message": log.error_message}
    except Exception:
        db.rollback()
        logger.exception("Historical backfill crashed")
        raise
    finally:
        db.close()
        _refresh_lock.release()
