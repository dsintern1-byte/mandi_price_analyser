"""CSV storage for historical prices. No SQL, no database.

Layout under data/historical/:
    prices/<commodity>_<year>.csv    the fetched, validated rows (one file per commodity and year)
    quality/rejected.csv             every row refused at validation, with the reason (append-only)
    quality/conflicts.csv            same market/day/variety/grade seen with different prices (append-only)
    state/checkpoint.csv             which (date, commodity) pairs were read in full (resumable runs)
    ml/ ...                          see ml_prep.py

Rules:
  * a row already in a CSV is never changed or removed by collection (insert-only);
  * the duplicate key is date + state + district + market + commodity + variety + grade;
  * writes are atomic (temp file + rename), so an interrupted run cannot corrupt a CSV.
"""
from __future__ import annotations

import csv
import json
import os
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .settings import HistSettings

FIELDS = ["date", "state", "district", "market", "commodity", "variety", "grade",
          "min_price", "max_price", "modal_price", "source", "fetched_at"]
KEY_FIELDS = ("date", "state", "district", "market", "commodity", "variety", "grade")
PRICE_FIELDS = ("min_price", "max_price", "modal_price")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def row_key(row: dict) -> tuple:
    return tuple(" ".join(str(row.get(f, "")).split()).casefold() for f in KEY_FIELDS)


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def write_csv_atomic(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def append_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def _sort_key(row: dict) -> tuple:
    return (row["date"], row["district"].casefold(), row["market"].casefold(),
            row["variety"].casefold(), row["grade"].casefold())


@dataclass
class AddResult:
    added: int = 0
    duplicates: int = 0          # same key, same prices: already stored
    conflicts: int = 0           # same key, different prices: existing row kept, difference logged
    files_touched: list[str] = field(default_factory=list)

    def merge(self, other: "AddResult") -> None:
        self.added += other.added
        self.duplicates += other.duplicates
        self.conflicts += other.conflicts
        self.files_touched.extend(f for f in other.files_touched if f not in self.files_touched)


class CsvStore:
    def __init__(self, cfg: HistSettings):
        self.cfg = cfg

    # ------------------------------------------------------------------ paths
    def partition_path(self, commodity: str, year: int | str) -> Path:
        return self.cfg.prices_dir / f"{commodity.lower()}_{year}.csv"

    def partitions(self) -> list[Path]:
        return sorted(self.cfg.prices_dir.glob("*.csv")) if self.cfg.prices_dir.exists() else []

    def read_all(self) -> list[dict]:
        rows: list[dict] = []
        for p in self.partitions():
            rows.extend(read_csv(p))
        return rows

    # ------------------------------------------------------------------ insert-only add
    def add_rows(self, rows: list[dict], source: str, fetched_at: str | None = None) -> AddResult:
        """Insert rows that are not stored yet. Existing rows are preserved exactly as they are."""
        fetched_at = fetched_at or utc_now()
        groups: dict[Path, list[dict]] = defaultdict(list)
        for r in rows:
            groups[self.partition_path(r["commodity"], r["date"][:4])].append(r)

        total, conflict_rows = AddResult(), []
        for path, incoming in groups.items():
            existing = read_csv(path)
            seen = {row_key(r): r for r in existing}
            additions, res = [], AddResult()
            for r in incoming:
                k = row_key(r)
                have = seen.get(k)
                if have is None:
                    new = {**r, "source": source, "fetched_at": fetched_at}
                    additions.append(new)
                    seen[k] = new
                    res.added += 1
                elif all(str(have.get(f, "")) == str(r[f]) for f in PRICE_FIELDS):
                    res.duplicates += 1
                else:
                    res.conflicts += 1
                    conflict_rows.append({
                        **{f: r[f] for f in KEY_FIELDS},
                        **{f"stored_{f}": have.get(f, "") for f in PRICE_FIELDS},
                        **{f"new_{f}": r[f] for f in PRICE_FIELDS},
                        "seen_at": fetched_at})
            if additions:
                merged = sorted(existing + additions, key=_sort_key)
                write_csv_atomic(path, FIELDS, merged)
                res.files_touched.append(str(path))
            total.merge(res)
        self._log_conflicts(conflict_rows)
        return total

    # ------------------------------------------------------------------ quality logs
    CONFLICT_FIELDS = [*KEY_FIELDS, *(f"stored_{f}" for f in PRICE_FIELDS),
                       *(f"new_{f}" for f in PRICE_FIELDS), "seen_at"]
    REJECT_FIELDS = ["logged_at", "reason", "date_requested", "commodity_requested", "raw"]

    def _log_conflicts(self, rows: list[dict]) -> None:
        if not rows:
            return
        path = self.cfg.quality_dir / "conflicts.csv"
        known = {(row_key(r), r.get("new_modal_price"), r.get("new_min_price"), r.get("new_max_price"))
                 for r in read_csv(path)}
        fresh = [r for r in rows
                 if (row_key(r), r["new_modal_price"], r["new_min_price"], r["new_max_price"]) not in known]
        append_csv(path, self.CONFLICT_FIELDS, fresh)

    def log_rejected(self, rejected: list[tuple[str, dict]], date_requested, commodity_requested) -> None:
        now = utc_now()
        rows = [{"logged_at": now, "reason": reason, "date_requested": str(date_requested),
                 "commodity_requested": commodity_requested,
                 "raw": json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)}
                for reason, raw in rejected]
        append_csv(self.cfg.quality_dir / "rejected.csv", self.REJECT_FIELDS, rows)


class Checkpoint:
    """Append-only log of finished (date, commodity) pairs. The newest entry for a pair wins.
    status: ok (rows read), empty (read in full, API had 0 rows), failed (not read; will be retried)."""
    FIELDS = ["date", "commodity", "status", "rows_fetched", "rows_added", "rows_rejected", "recorded_at", "message"]

    def __init__(self, cfg: HistSettings):
        self.path = cfg.state_dir / "checkpoint.csv"
        self._latest: dict[tuple[str, str], dict] = {}
        for r in read_csv(self.path):
            self._latest[(r["date"], r["commodity"])] = r

    def status(self, day, commodity: str) -> str | None:
        r = self._latest.get((str(day), commodity))
        return r["status"] if r else None

    def record(self, day, commodity: str, status: str, fetched=0, added=0, rejected=0, message="") -> None:
        row = {"date": str(day), "commodity": commodity, "status": status, "rows_fetched": fetched,
               "rows_added": added, "rows_rejected": rejected, "recorded_at": utc_now(),
               "message": str(message)[:300]}
        append_csv(self.path, self.FIELDS, [row])
        self._latest[(str(day), commodity)] = row

    def entries(self) -> list[dict]:
        return list(self._latest.values())


@contextmanager
def run_lock(cfg: HistSettings):
    """One collector at a time: two concurrent runs could interleave CSV rewrites."""
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.state_dir / "collect.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError(f"another run holds {path}. If no collection is running, delete that file.") from None
    try:
        os.write(fd, f"pid={os.getpid()} at={utc_now()}\n".encode())
        os.close(fd)
        yield
    finally:
        if os.path.exists(path):
            os.unlink(path)
