"""Day-by-day historical collection with date filtering, resume, retries and a circuit breaker."""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from .client import ApiError, AuthError, FilterIgnoredError, HistClient
from .commodities import HistCommodity
from .settings import HistSettings
from .store import AddResult, Checkpoint, CsvStore
from .validate import validate_row


@dataclass
class RunSummary:
    pairs_total: int = 0
    pairs_skipped: int = 0          # already done in an earlier run
    pairs_ok: int = 0               # read in full, had rows
    pairs_empty: int = 0            # read in full, API had no rows that day
    pairs_failed: int = 0
    api_rows: int = 0
    rejected: Counter = field(default_factory=Counter)
    stored: AddResult = field(default_factory=AddResult)
    requests: int = 0
    failed_requests: int = 0
    aborted: str | None = None
    failures: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        """Derived strictly from counts. 'COMPLETE' needs real rows and no gaps."""
        if self.aborted:
            return "ABORTED"
        if self.pairs_failed:
            return "PARTIAL"
        if self.stored.added + self.stored.duplicates == 0 and self.pairs_ok == 0:
            return "NO DATA"
        return "COMPLETE"


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def collect(cfg: HistSettings, client: HistClient, store: CsvStore, commodities: tuple[HistCommodity, ...],
            start: date, end: date, *, force: bool = False, source: str | None = None,
            progress=print, sleep=time.sleep) -> RunSummary:
    ck = Checkpoint(cfg)
    s = RunSummary()
    source = source or f"data.gov.in:{cfg.resource_id}"
    consecutive_failures = 0
    last_month = None

    for day in daterange(start, end):
        if (day.year, day.month) != last_month:
            last_month = (day.year, day.month)
            progress(f"  {day:%Y-%m}: requests={client.requests} stored+{s.stored.added} "
                     f"empty={s.pairs_empty} failed={s.pairs_failed}")
        for commodity in commodities:
            s.pairs_total += 1
            if not force and ck.status(day, commodity.name) in {"ok", "empty"}:
                s.pairs_skipped += 1
                continue

            try:
                got = client.fetch_day(commodity, day)
            except (AuthError, FilterIgnoredError) as exc:
                # Configuration problems: every further request would fail the same way.
                s.aborted = f"{type(exc).__name__}: {exc}"
                s.requests, s.failed_requests = client.requests, client.failed_requests
                return s
            except ApiError as exc:
                s.pairs_failed += 1
                s.failures.append(f"{day} {commodity.name}: {str(exc)[:140]}")
                ck.record(day, commodity.name, "failed", message=str(exc))
                consecutive_failures += 1
                if consecutive_failures >= cfg.max_consecutive_failures:
                    s.aborted = (f"{consecutive_failures} requests failed in a row (last: {str(exc)[:160]}). "
                                 "The host may be blocking you (data.gov.in is reported to refuse "
                                 "non-Indian IPs) or is down. Fix that, then re-run: finished days are skipped.")
                    s.requests, s.failed_requests = client.requests, client.failed_requests
                    return s
                sleep(cfg.request_delay)
                continue
            consecutive_failures = 0

            good, rejected = [], []
            for raw in got.records:
                checked = validate_row(raw, state=cfg.state, expected_commodity=commodity, expected_date=day)
                if checked.ok:
                    good.append(checked.row)
                else:
                    rejected.append((checked.reason, raw))
            s.api_rows += len(got.records)
            s.rejected.update(r for r, _ in rejected)
            if rejected:
                store.log_rejected(rejected, day, commodity.name)

            added = AddResult()
            if good:
                added = store.add_rows(good, source=source)
                s.stored.merge(added)

            if got.records:
                s.pairs_ok += 1
                ck.record(day, commodity.name, "ok", fetched=len(got.records), added=added.added,
                          rejected=len(rejected))
            else:
                s.pairs_empty += 1
                ck.record(day, commodity.name, "empty")
            sleep(cfg.request_delay)

    s.requests, s.failed_requests = client.requests, client.failed_requests
    return s


def format_summary(s: RunSummary, start: date, end: date) -> str:
    lines = [
        f"Collection {s.verdict}: {start} to {end}",
        f"  (day, commodity) pairs: {s.pairs_total}  skipped(already done)={s.pairs_skipped}  "
        f"with rows={s.pairs_ok}  empty={s.pairs_empty}  failed={s.pairs_failed}",
        f"  API rows received: {s.api_rows}",
        f"  stored new: {s.stored.added}   already stored: {s.stored.duplicates}   "
        f"conflicts (existing kept): {s.stored.conflicts}",
        f"  rejected at validation: {sum(s.rejected.values())}"
        + (f"  {dict(s.rejected)}" if s.rejected else ""),
        f"  HTTP requests: {s.requests} (failed attempts: {s.failed_requests})",
    ]
    if s.aborted:
        lines.append(f"  ABORTED: {s.aborted}")
    if s.failures:
        lines.append("  first failures:\n    " + "\n    ".join(s.failures[:3]) + "\n  (re-run to retry them)")
    if s.verdict == "NO DATA":
        lines.append("  No records were stored. 'Empty' means the API answered but held nothing for those "
                     "dates; run `probe` to see whether this resource covers the period.")
    return "\n".join(lines)
