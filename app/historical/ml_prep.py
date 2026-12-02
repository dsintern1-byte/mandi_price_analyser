"""Validate stored CSV rows and prepare datasets for ML training, price prediction and reports.

Reads prices/*.csv (never modifies them) and writes to ml/:
    training_dataset.csv          rows that passed every check, plus calendar features
    daily_commodity_summary.csv   one row per commodity and date (the series for forecasting/reports)
    flagged_outliers.csv          rows excluded as outliers (kept in prices/, listed here for review)
    rejected_for_ml.csv           rows that failed a hard check, with the reason
    quality_report.json / .md     counts, coverage, gaps and a READY / NOT READY verdict per commodity

Nothing is filled, interpolated or invented: a day with no reports is simply absent, and the report
says how many such days there are.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import mean, median

from .settings import HistSettings
from .store import CsvStore, KEY_FIELDS, read_csv, row_key, utc_now, write_csv_atomic
from .validate import check_price_order, parse_date

TRAIN_FIELDS = ["date", "state", "district", "market", "commodity", "variety", "grade",
                "min_price", "max_price", "modal_price", "year", "month", "day_of_week", "day_of_year"]
SUMMARY_FIELDS = ["date", "commodity", "n_reports", "n_markets", "avg_modal", "median_modal",
                  "lowest_min", "highest_max"]
REJECT_FIELDS = ["reason", *TRAIN_FIELDS[:10]]


def _num(s: str) -> Decimal:
    return Decimal(s)


def prepare(cfg: HistSettings, store: CsvStore | None = None) -> dict:
    store = store or CsvStore(cfg)
    raw = store.read_all()
    rejected: list[dict] = []
    seen: set[tuple] = set()
    clean: list[dict] = []

    # ---- hard checks ------------------------------------------------------------------
    for r in raw:
        d = parse_date(r.get("date"))
        reason = None
        if d is None:
            reason = "bad_date"
        elif d.isoformat() != r["date"]:
            reason = "date_not_iso"
        else:
            reason = check_price_order(r)
        if reason is None:
            k = row_key(r)
            if k in seen:
                reason = "duplicate_key"
            seen.add(k)
        if reason:
            rejected.append({"reason": reason, **{f: r.get(f, "") for f in REJECT_FIELDS[1:]}})
        else:
            clean.append(r)

    # ---- outlier flags (soft): modal vs the median of its commodity-month ---------------
    groups: dict[tuple, list[Decimal]] = defaultdict(list)
    for r in clean:
        groups[(r["commodity"], r["date"][:7])].append(_num(r["modal_price"]))
    medians = {g: median(v) for g, v in groups.items() if len(v) >= cfg.outlier_min_group}
    ratio = Decimal(str(cfg.outlier_ratio))
    training, flagged = [], []
    for r in clean:
        med = medians.get((r["commodity"], r["date"][:7]))
        modal = _num(r["modal_price"])
        if med and (modal > med * ratio or modal < med / ratio):
            flagged.append({"reason": f"modal_vs_month_median_x{cfg.outlier_ratio}", **{f: r[f] for f in REJECT_FIELDS[1:]}})
            continue
        d = date.fromisoformat(r["date"])
        training.append({**{f: r[f] for f in TRAIN_FIELDS[:10]}, "year": d.year, "month": d.month,
                         "day_of_week": d.weekday(), "day_of_year": d.timetuple().tm_yday})
    training.sort(key=lambda r: (r["commodity"], r["date"], r["district"], r["market"], r["variety"], r["grade"]))

    # ---- daily series --------------------------------------------------------------------
    by_day: dict[tuple, list[dict]] = defaultdict(list)
    for r in training:
        by_day[(r["commodity"], r["date"])].append(r)
    summary = []
    for (commodity, day), rows in sorted(by_day.items()):
        modals = [_num(x["modal_price"]) for x in rows]
        summary.append({
            "date": day, "commodity": commodity, "n_reports": len(rows),
            "n_markets": len({x["market"].casefold() for x in rows}),
            "avg_modal": f"{mean(modals):.2f}", "median_modal": f"{median(modals):.2f}",
            "lowest_min": min(_num(x["min_price"]) for x in rows),
            "highest_max": max(_num(x["max_price"]) for x in rows)})

    # ---- write outputs (the prices/ CSVs are only read) -------------------------------------
    write_csv_atomic(cfg.ml_dir / "training_dataset.csv", TRAIN_FIELDS, training)
    write_csv_atomic(cfg.ml_dir / "daily_commodity_summary.csv", SUMMARY_FIELDS, summary)
    write_csv_atomic(cfg.ml_dir / "rejected_for_ml.csv", REJECT_FIELDS, rejected)
    write_csv_atomic(cfg.ml_dir / "flagged_outliers.csv", REJECT_FIELDS, flagged)

    report = build_report(cfg, raw, training, rejected, flagged, summary)
    (cfg.ml_dir / "quality_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (cfg.ml_dir / "quality_report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def build_report(cfg, raw, training, rejected, flagged, summary) -> dict:
    per: dict[str, dict] = {}
    commodities = sorted({r["commodity"] for r in raw} | set(cfg.commodities))
    for c in commodities:
        rows = [r for r in training if r["commodity"] == c]
        days = sorted({r["date"] for r in rows})
        info = {"raw_rows": sum(1 for r in raw if r["commodity"] == c), "training_rows": len(rows),
                "distinct_dates": len(days), "markets": len({r["market"].casefold() for r in rows}),
                "first_date": days[0] if days else None, "last_date": days[-1] if days else None}
        if days:
            span = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1
            info["calendar_days_in_span"] = span
            info["calendar_days_without_reports"] = span - len(days)   # reported, never filled
            months = Counter(d[:7] for d in days)
            info["dates_with_data_by_month"] = dict(sorted(months.items()))
        problems = []
        if info["training_rows"] < cfg.ml_min_rows:
            problems.append(f"only {info['training_rows']} usable rows (need {cfg.ml_min_rows})")
        if info["distinct_dates"] < cfg.ml_min_days:
            problems.append(f"only {info['distinct_dates']} dates with data (need {cfg.ml_min_days})")
        info["ml_ready"] = not problems
        info["not_ready_reasons"] = problems
        per[c] = info
    return {
        "generated_at": utc_now(),
        "state": cfg.state,
        "raw_rows": len(raw), "training_rows": len(training),
        "rejected_rows": len(rejected), "rejected_by_reason": dict(Counter(r["reason"] for r in rejected)),
        "flagged_outlier_rows": len(flagged),
        "daily_series_rows": len(summary),
        "thresholds": {"ml_min_rows": cfg.ml_min_rows, "ml_min_days": cfg.ml_min_days,
                       "outlier_ratio": cfg.outlier_ratio, "outlier_min_group": cfg.outlier_min_group},
        "commodities": per,
        "all_ready": bool(per) and all(v["ml_ready"] for v in per.values()),
        "notes": ["No values were filled, interpolated or generated.",
                  "Days without reports (Sundays, holidays, no data) are absent, not zero."],
    }


def render_markdown(rep: dict) -> str:
    out = [f"# MandiLens historical data quality report", "",
           f"Generated {rep['generated_at']} for {rep['state']}.", "",
           f"- raw rows read: **{rep['raw_rows']}**",
           f"- usable for training: **{rep['training_rows']}**",
           f"- rejected (hard checks): **{rep['rejected_rows']}** {rep['rejected_by_reason'] or ''}",
           f"- flagged as outliers and excluded: **{rep['flagged_outlier_rows']}**",
           f"- overall: **{'READY' if rep['all_ready'] else 'NOT READY'}**", "",
           "| Commodity | Rows | Dates | Markets | First | Last | Days w/o reports | ML ready |",
           "|---|---:|---:|---:|---|---|---:|---|"]
    for c, v in rep["commodities"].items():
        out.append(f"| {c} | {v['training_rows']} | {v['distinct_dates']} | {v['markets']} | "
                   f"{v['first_date'] or '-'} | {v['last_date'] or '-'} | "
                   f"{v.get('calendar_days_without_reports', '-')} | "
                   f"{'yes' if v['ml_ready'] else 'NO: ' + '; '.join(v['not_ready_reasons'])} |")
    out += ["", *[f"> {n}" for n in rep["notes"]], ""]
    return "\n".join(out)
