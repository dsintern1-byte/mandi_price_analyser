"""Train and test a price-forecasting model on the historical CSVs.

    python -m scripts.forecast backtest                      # train before 2026-12-01, test on Dec 2026
    python -m scripts.forecast backtest --test-from 2026-11-01 --wide-from 2026-10-01
    python -m scripts.forecast train-final --before 2026-11-01   # delete old model, train only before Nov 2026
    python -m scripts.forecast evaluate                      # test that saved model on Nov + Dec 2026
    python -m scripts.forecast train-final                   # train on ALL data (only after you are happy)
    python -m scripts.forecast predict                       # forecast each market's price ~7 days ahead
    python -m scripts.forecast predict --publish             # proven crops only + calibrated 80% ranges -> forecasts_publish.csv
                                                             # (past-dated and >10% forecasts go to forecasts_withheld.csv)
    python -m scripts.forecast walkforward                   # retrain every month, test the next: is the model going stale?
    python -m scripts.forecast walkforward --first-test 2026-01-01 --step-months 2   # faster

Run `python -m scripts.historical_data prepare-ml` first (it writes ml/training_dataset.csv).
Only files under data/historical/ml are written; the price CSVs and the database are never touched.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta

from app.historical import forecast as fc
from app.historical.settings import ConfigError, load_settings


def _d(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def cmd_backtest(cfg, args) -> int:
    wide = None if args.no_wide else (args.wide_from or args.test_from - timedelta(days=30))
    rep = fc.run_backtest(cfg.ml_dir, args.test_from, wide, args.horizon)
    print(fc.render_markdown(rep))
    print(f"Saved: {cfg.ml_dir / 'forecast_report.md'} (+ .json and backtest_predictions_*.csv)")
    return 0


def cmd_walkforward(cfg, args) -> int:
    from app.historical import walkforward as wf
    print(f"Walk-forward backtest from {args.first_test}: one model fit per fold, this can take several minutes.")
    rep = wf.run_walkforward(cfg.ml_dir, args.first_test, args.step_months, args.horizon, args.last_test, args.boot)
    print(wf.render_markdown(rep))
    print(f"Saved: {cfg.ml_dir / 'walkforward_report.md'} (+ .json and walkforward_predictions.csv)")
    return 0


def cmd_train_final(cfg, args) -> int:
    path = fc.train_final(cfg.ml_dir, args.horizon, args.before, args.prices_only)
    scope = f"only data before {args.before} (everything later is kept for testing)" if args.before else "ALL data"
    print(f"Old model deleted. New model trained on {scope} and saved to {path}")
    return 0


def cmd_evaluate(cfg, args) -> int:
    rep = fc.evaluate_saved(cfg.ml_dir, args.test_from)
    print(fc.render_markdown(rep))
    print(f"Saved: {cfg.ml_dir / 'saved_model_test.md'}")
    return 0


def cmd_predict(cfg, args) -> int:
    out, info = fc.forecast_latest(cfg.ml_dir, args.max_age_days)
    print(f"Model trained through {info['model_trained_through']}; data ends {info['data_last_day']}; "
          f"horizon {info['horizon_days']} days")
    print(f"Forecast {info['series_forecast']} of {info['series_total']} market series "
          f"({info['series_skipped_stale']} skipped: no report in the last {args.max_age_days} days)")
    if out.empty:
        print("Nothing to forecast: collect fresher data first.")
        return 1
    summ = out.groupby("commodity").agg(markets=("market", "count"), median_change_pct=("expected_change_pct", "median"))
    print(summ.round(2).to_string())
    print(f"\nSaved {len(out)} forecasts to {cfg.ml_dir / 'forecasts_latest.csv'} (internal: all crops, uncalibrated ranges)")
    supported_only = args.supported_only or args.publish
    ranges = args.calibrated_ranges or args.publish
    if supported_only or ranges:
        from app.historical import publish
        try:
            pub, notes = publish.finalize(cfg.ml_dir, out, info, supported_only=supported_only, calibrated_ranges=ranges)
        except publish.GateError as exc:
            print(f"\nNot publishing: {exc}")
            return 2
        print()
        for n in notes:
            print(n)
        crops_left = not pub.empty
        pub, withheld, fnotes = publish.apply_publish_filters(
            pub, args.as_of or date.today(), None if args.no_future_check else args.min_days_ahead,
            args.max_change_pct or None)
        for n in fnotes:
            print(n)
        held_path = cfg.ml_dir / "forecasts_withheld.csv"
        if len(withheld):
            withheld.to_csv(held_path, index=False)
            print(f"The withheld rows and the reason for each are in {held_path}")
        elif held_path.exists():
            held_path.unlink()                      # never leave a stale list from an earlier run
        if pub.empty:
            print("Nothing to publish: " + ("every remaining forecast was withheld by the date/size filters."
                                            if crops_left else "no crop has a proven edge in the latest walk-forward test."))
            return 1
        path = cfg.ml_dir / "forecasts_publish.csv"
        pub.to_csv(path, index=False)
        print(f"Saved {len(pub)} publishable forecasts to {path}")
        if ranges:
            print("Use range_low_80 / range_high_80 only where range_status is 'calibrated (80%)'. "
                  "The old likely_low_p10 / likely_high_p90 columns are NOT calibrated.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backtest", help="train on data before --test-from, then test on the rest")
    b.add_argument("--test-from", type=_d, default=date(2026, 12, 1), help="first held-out target date (default 2026-12-01)")
    b.add_argument("--wide-from", type=_d, help="start of a longer second check (default: 30 days earlier)")
    b.add_argument("--no-wide", action="store_true", help="skip the longer second check")
    b.add_argument("--horizon", type=int, default=7)
    w = sub.add_parser("walkforward", help="retrain every month and test the next: staleness and per-crop verdicts")
    w.add_argument("--first-test", type=_d, default=date(2025, 7, 1), help="first month to test (default 2025-07-01)")
    w.add_argument("--last-test", type=_d, help="last forecast-issue date to include (default: end of data)")
    w.add_argument("--step-months", type=int, default=1, help="retrain every N months (default 1)")
    w.add_argument("--horizon", type=int, default=7)
    w.add_argument("--boot", type=int, default=2000, help="bootstrap resamples for the intervals")
    t = sub.add_parser("train-final", help="delete the old model, train a new one and save it")
    t.add_argument("--before", type=_d, help="train ONLY on data before this date, keeping the rest for testing")
    t.add_argument("--prices-only", action="store_true", help="skip the MSP and district features")
    t.add_argument("--horizon", type=int, default=7)
    e = sub.add_parser("evaluate", help="test the SAVED model on data it never saw")
    e.add_argument("--test-from", type=_d, help="first test date (default: the model's training cut-off)")
    p = sub.add_parser("predict", help="forecast from the saved final model")
    p.add_argument("--max-age-days", type=int, default=7, help="skip markets with no report this recently")
    p.add_argument("--supported-only", action="store_true",
                   help="write forecasts_publish.csv with only crops the walk-forward test proved better than 'price stays the same'")
    p.add_argument("--calibrated-ranges", action="store_true", help="add range_low_80 / range_high_80 (calibrated)")
    p.add_argument("--publish", action="store_true", help="shortcut for --supported-only --calibrated-ranges")
    p.add_argument("--min-days-ahead", type=int, default=1,
                   help="published forecasts must be for a date at least this many days after today (default 1)")
    p.add_argument("--no-future-check", action="store_true", help="publish forecasts even if their date has passed")
    p.add_argument("--max-change-pct", type=float, default=10.0,
                   help="withhold forecasts whose expected change is larger than this (default 10; 0 = no limit)")
    p.add_argument("--as-of", type=_d, help="treat this date as today (default: the real date)")
    args = ap.parse_args(argv)
    try:
        cfg = load_settings()
        return {"backtest": cmd_backtest, "train-final": cmd_train_final, "evaluate": cmd_evaluate, "walkforward": cmd_walkforward,
                "predict": cmd_predict}[args.cmd](cfg, args)
    except (ConfigError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
