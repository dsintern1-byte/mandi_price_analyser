"""Live diagnostic: test every source x commodity independently against the REAL services.

    python -m scripts.check_sources                       # all sources, all five commodities
    python -m scripts.check_sources --source datagov      # one source
    python -m scripts.check_sources --commodity Gram      # one commodity
    python -m scripts.check_sources --store               # also save valid rows (with source tracking)

Nothing is written to the database unless --store is given, and nothing is ever made up: what you
see is what each source actually returned (rejected rows are counted, never "repaired").
"""
from __future__ import annotations

import argparse
import sys

from app.commodities import COMMODITY_NAMES, normalize_commodity
from app.config import settings
from app.services.ingest import _collect, upsert_prices_detailed, utcnow
from app.sources.base import VERIFICATION
from app.sources.http import redact
from app.sources.registry import build_sources


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", help="datagov | datagov_variety | legacy | enam")
    ap.add_argument("--commodity", help="Wheat | Mustard | Bajra | Soybean | Gram")
    ap.add_argument("--store", action="store_true", help="save valid rows to MySQL")
    args = ap.parse_args()

    commodities = COMMODITY_NAMES
    if args.commodity:
        c = normalize_commodity(args.commodity)
        if not c:
            raise SystemExit(f"Unsupported commodity '{args.commodity}'. Use one of {list(COMMODITY_NAMES)}")
        commodities = (c,)

    sources = [s for s in build_sources() if not args.source or s.name == args.source]
    if not sources:
        raise SystemExit("No such source. Known: datagov, datagov_variety, legacy, enam")

    db = None
    if args.store:
        from app.database import SessionLocal
        db = SessionLocal()

    print(f"State: {settings.target_state}   (rows for any other state are rejected)\n")
    problems = 0
    for src in sources:
        usable, why = src.configured()
        print(f"== {src.label}  [{src.name}, {src.role}, priority {src.priority}]")
        probe = getattr(src, "probe", None)
        if probe:
            ok, detail = probe()
            print(f"   site reachable: {'yes' if ok else 'NO'} ({detail})")
        if not usable:
            print(f"   SKIPPED: {why}\n")
            continue
        src.begin_run()
        for c in commodities:
            got = _collect(src, c)
            if got.rows:
                status, dates = "OK", sorted({r["price_date"] for r in got.rows.values()})
                extra = f"latest date {dates[-1]}"
            elif got.api_failed:
                status, extra = "FAILED", redact(got.error or "")
                problems += 1
            else:
                status, extra = "NO DATA", "the source answered but has no record for this commodity"
            print(f"   {c:<8} {status:<8} requests={got.requests} failed={got.failed_requests} pages={got.pages} "
                  f"fetched={got.fetched} valid={len(got.rows)} rejected={got.rejected}  {extra}")
            for sample in got.samples[:2]:
                print(f"            rejected e.g. {sample}")
            if got.rows:
                r = next(iter(got.rows.values()))
                print(f"            sample: {r['price_date']} {r['district']} / {r['market']} "
                      f"min {r['min_price']} max {r['max_price']} modal {r['modal_price']}")
                if db is not None and src.role != VERIFICATION:
                    stats = upsert_prices_detailed(db, list(got.rows.values()), utcnow(),
                                                   source=src.name, priority=src.priority)
                    db.commit()
                    print(f"            stored: {stats['inserted']} new, {stats['updated']} updated, "
                          f"{stats['conflicts']} conflicts")
        print()
    if db is not None:
        db.close()
    print("Done." + ("" if not problems else f" {problems} source/commodity check(s) FAILED."))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
