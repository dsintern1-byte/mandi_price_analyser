"""Configurable retention for the historical CSVs. Nothing here deletes anything on its own.

Policy (all configurable, see HistSettings / HIST_RETENTION_*):
  * deletion may only be applied on/after the trigger date each year (default 26 December);
  * "eligible" rows are those dated before (today - keep_days) (default 730 days = a rolling 2 years);
  * only prices/*.csv rows are eligible; unparseable dates are never eligible;
  * two steps: `plan` shows exactly what is eligible and yields a token that is tied to the current
    files and cutoff; `apply` needs that same token, so it can only delete what you were shown;
  * a backup copy of every touched file is made first (HIST_RETENTION_BACKUP, default on);
  * collection and ML preparation never call this module.
"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .settings import HistSettings
from .store import FIELDS, CsvStore, append_csv, read_csv, utc_now, write_csv_atomic
from .validate import parse_date


@dataclass
class FilePlan:
    path: str
    total_rows: int
    eligible_rows: int
    sha256: str

    @property
    def remaining_rows(self) -> int:
        return self.total_rows - self.eligible_rows


@dataclass
class Plan:
    today: date
    trigger: date
    cutoff: date
    files: list[FilePlan] = field(default_factory=list)
    token: str = ""

    @property
    def allowed(self) -> bool:
        return self.today >= self.trigger

    @property
    def eligible_rows(self) -> int:
        return sum(f.eligible_rows for f in self.files)

    @property
    def total_rows(self) -> int:
        return sum(f.total_rows for f in self.files)


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_plan(cfg: HistSettings, today: date | None = None) -> Plan:
    today = today or date.today()
    plan = Plan(today=today, trigger=cfg.retention_trigger(today),
                cutoff=today - timedelta(days=cfg.retention_keep_days))
    for p in CsvStore(cfg).partitions():
        rows = read_csv(p)
        eligible = sum(1 for r in rows if (d := parse_date(r.get("date"))) is not None and d < plan.cutoff)
        plan.files.append(FilePlan(str(p), len(rows), eligible, _sha(p)))
    digest = hashlib.sha256(json.dumps(
        [plan.cutoff.isoformat(), [(f.path, f.eligible_rows, f.sha256) for f in plan.files]]).encode()).hexdigest()
    plan.token = digest[:12]
    state = cfg.state_dir
    state.mkdir(parents=True, exist_ok=True)
    (state / "retention_plan.json").write_text(json.dumps({
        "created_at": utc_now(), "today": today.isoformat(), "trigger": plan.trigger.isoformat(),
        "cutoff": plan.cutoff.isoformat(), "allowed_now": plan.allowed, "token": plan.token,
        "eligible_rows": plan.eligible_rows, "files": [f.__dict__ for f in plan.files]}, indent=2),
        encoding="utf-8")
    return plan


def describe(plan: Plan, cfg: HistSettings) -> str:
    lines = [f"Retention plan (today {plan.today})",
             f"  policy: delete only on/after {plan.trigger}; keep the last {cfg.retention_keep_days} days "
             f"(rows dated before {plan.cutoff} are eligible)",
             f"  eligible: {plan.eligible_rows} of {plan.total_rows} rows"]
    for f in plan.files:
        if f.eligible_rows:
            lines.append(f"    {f.path}: delete {f.eligible_rows}, keep {f.remaining_rows}"
                         + ("  (file would be removed)" if f.remaining_rows == 0 else ""))
    if plan.eligible_rows == 0:
        lines.append("  nothing is eligible; there is nothing to delete.")
    elif not plan.allowed:
        lines.append(f"  NOT ALLOWED YET: deletion opens on {plan.trigger}. This plan is only a preview.")
    else:
        lines += [f"  backup before deleting: {'yes' if cfg.retention_backup else 'NO (disabled)'}",
                  f"  to delete exactly this, confirm with token: {plan.token}"]
    return "\n".join(lines)


class RetentionError(Exception):
    pass


def apply_plan(cfg: HistSettings, token: str, today: date | None = None) -> dict:
    """Delete the eligible rows, but only if the trigger date has passed and `token` matches a freshly
    computed plan (i.e. nothing changed since you reviewed it)."""
    plan = make_plan(cfg, today)
    if not plan.allowed:
        raise RetentionError(f"deletion is not allowed before {plan.trigger} (today is {plan.today})")
    if plan.eligible_rows == 0:
        raise RetentionError("nothing is eligible for deletion")
    if not token or token.strip() != plan.token:
        raise RetentionError("confirmation token does not match the current plan (files or date changed). "
                             "Run `retention plan` again and review it.")

    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    result = {"deleted_rows": 0, "files": [], "backup_dir": None}
    log_rows = []
    for f in plan.files:
        if not f.eligible_rows:
            continue
        path = Path(f.path)
        rows = read_csv(path)
        keep = [r for r in rows if not ((d := parse_date(r.get("date"))) is not None and d < plan.cutoff)]
        deleted = len(rows) - len(keep)
        backup = ""
        if cfg.retention_backup:
            dest = cfg.backup_dir / stamp
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest / path.name)
            backup = str(dest / path.name)
            result["backup_dir"] = str(dest)
        if keep:
            write_csv_atomic(path, FIELDS, keep)
        else:
            path.unlink()
        result["deleted_rows"] += deleted
        result["files"].append({"file": f.path, "deleted": deleted, "kept": len(keep)})
        log_rows.append({"applied_at": utc_now(), "file": f.path, "cutoff": plan.cutoff.isoformat(),
                         "rows_deleted": deleted, "rows_kept": len(keep), "backup": backup})
    append_csv(cfg.state_dir / "retention_log.csv",
               ["applied_at", "file", "cutoff", "rows_deleted", "rows_kept", "backup"], log_rows)
    return result
