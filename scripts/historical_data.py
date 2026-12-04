"""MandiLens historical data (CSV only; the SQL database and the live refresh are never touched).

    python -m scripts.historical_data probe                 # verify endpoints + real record availability
    python -m scripts.historical_data collect               # fetch 2024-01-01 .. today into CSVs
    python -m scripts.historical_data collect --from 2025-01-01 --to 2025-03-31 --commodity Maize
    python -m scripts.historical_data status                # what is stored, gaps, failures
    python -m scripts.historical_data prepare-ml            # validate + build ML / report datasets
    python -m scripts.historical_data retention plan        # preview eligible deletions (deletes nothing)
    python -m scripts.historical_data retention apply       # delete, after typing the confirmation

Run `probe` first, from an Indian network (data.gov.in is reported to refuse foreign IPs).
Needs DATA_GOV_API_KEY in .env (the same key the live pipeline uses).
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date, datetime

from app.historical import ml_prep, retention
from app.historical.client import HistClient
from app.historical.collector import collect, format_summary
from app.historical.commodities import resolve
from app.historical.probe import run_probe
from app.historical.settings import ConfigError, load_settings
from app.historical.store import Checkpoint, CsvStore, run_lock


def _d(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def cmd_probe(cfg, args) -> int:
    commodities = resolve(args.commodity or cfg.commodities)
    only = getattr(args, "only", None)
    report = run_probe(cfg, HistClient(cfg), commodities, date.today(),
                       check_mirror=(only in (None, "dharun")) and not args.no_mirror,
                       check_datagov=only in (None, "datagov"))
    dg, dh = report["datagov"], report["dharun"]
    print(f"\nVERDICT data.gov.in    : {dg['status']}")
    print(f"VERDICT api.dharun.dev : {dh['status']}  (live feed, last 30 days only; never used for history)")
    ok = dg["status"] == "WORKING"
    print("\n" + ("data.gov.in returned valid historical records; `collect` can proceed."
                   if ok else "data.gov.in historical availability is NOT confirmed. Do not rely on this source yet."))
    return 0 if ok else 1


def cmd_collect(cfg, args) -> int:
    commodities = resolve(args.commodity or cfg.commodities)
    start = args.from_date or cfg.start_date
    end = args.to_date or cfg.effective_end()
    if end < start:
        print("--to is before --from")
        return 2
    if end > date.today():
        end = date.today()
    if not cfg.api_key:
        print("DATA_GOV_API_KEY is not set. Add it to .env (free key: data.gov.in > My Account).")
        return 2
    client = HistClient(cfg)
    print(f"Collecting {', '.join(c.name for c in commodities)} for {cfg.state}, {start} to {end}")
    print(f"Writing CSVs under {cfg.data_dir} (no database). Finished days are skipped on re-runs.")
    try:
        with run_lock(cfg):
            summary = collect(cfg, client, CsvStore(cfg), commodities, start, end, force=args.force)
    except RuntimeError as exc:
        print(exc)
        return 2
    print(format_summary(summary, start, end))
    return 0 if summary.verdict == "COMPLETE" else 1


def cmd_status(cfg, args) -> int:
    store = CsvStore(cfg)
    rows = store.read_all()
    print(f"Data directory: {cfg.data_dir}")
    if not rows:
        print("No historical rows stored yet.")
    else:
        for c in sorted({r['commodity'] for r in rows}):
            cr = [r for r in rows if r['commodity'] == c]
            days = sorted({r['date'] for r in cr})
            print(f"  {c:<6} rows={len(cr):>7}  dates={len(days):>4}  {days[0]} .. {days[-1]}  "
                  f"markets={len({r['market'].casefold() for r in cr})}")
        by_month = Counter(r['date'][:7] for r in rows)
        print("  rows per month:", ", ".join(f"{m}:{n}" for m, n in sorted(by_month.items())))
    ck = Checkpoint(cfg).entries()
    if ck:
        st = Counter(e["status"] for e in ck)
        print(f"  checkpoint: {dict(st)}  (failed pairs are retried by the next `collect`)")
    return 0


def cmd_prepare(cfg, args) -> int:
    rep = ml_prep.prepare(cfg)
    print(ml_prep.render_markdown(rep))
    print(f"Files written to {cfg.ml_dir}")
    return 0 if rep["all_ready"] else 1


def cmd_retention(cfg, args) -> int:
    today = date.today()
    plan = retention.make_plan(cfg, today)
    print(retention.describe(plan, cfg))
    if args.action == "plan":
        return 0
    if not plan.allowed or plan.eligible_rows == 0:
        return 1
    token = args.token
    if not token:
        if not sys.stdin.isatty():
            print("Refusing to delete without --token in a non-interactive run.")
            return 2
        typed = input(f"\nThis permanently removes {plan.eligible_rows} rows"
                      f"{' (a backup is kept)' if cfg.retention_backup else ' with NO backup'}.\n"
                      f"Type exactly `DELETE {plan.token}` to confirm: ").strip()
        if typed != f"DELETE {plan.token}":
            print("Confirmation not given; nothing was deleted.")
            return 1
        token = plan.token
    try:
        res = retention.apply_plan(cfg, token, today)
    except retention.RetentionError as exc:
        print(f"Nothing deleted: {exc}")
        return 1
    print(f"Deleted {res['deleted_rows']} rows. Backup: {res['backup_dir'] or 'none'}")
    print("Re-run `prepare-ml` so the ML datasets reflect the remaining data.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="verify endpoints and real historical availability")
    p.add_argument("--commodity", action="append")
    p.add_argument("--no-mirror", action="store_true", help="skip the api.dharun.dev 30-day-limit check")
    p.add_argument("--only", choices=["datagov", "dharun"], help="test just one source")
    p.set_defaults(fn=cmd_probe)
    p = sub.add_parser("collect", help="fetch history into CSV files")
    p.add_argument("--from", dest="from_date", type=_d)
    p.add_argument("--to", dest="to_date", type=_d)
    p.add_argument("--commodity", action="append")
    p.add_argument("--force", action="store_true", help="re-read days that are already marked done")
    p.set_defaults(fn=cmd_collect)
    p = sub.add_parser("status", help="show what is stored")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("prepare-ml", help="validate and build ML / report datasets")
    p.set_defaults(fn=cmd_prepare)
    p = sub.add_parser("retention", help="retention policy (never deletes without confirmation)")
    p.add_argument("action", choices=["plan", "apply"])
    p.add_argument("--token", help="confirmation token printed by `retention plan`")
    p.set_defaults(fn=cmd_retention)
    args = ap.parse_args(argv)
    try:
        cfg = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}")
        return 2
    try:
        return args.fn(cfg, args)
    except ValueError as exc:      # e.g. unsupported commodity
        print(exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
