"""Walk-forward backtest: does the forecast model go stale, and for which crops does it beat "price stays the same"?

For every month M from `first_test` onward:
    * RETRAINED model: trained only on samples whose every possible target day lies before M starts
      (exactly the rule `forecast.split_by_target` uses), then asked to forecast every sample whose
      ORIGIN day (the day the forecast is issued) falls in M.
    * STALE model: the single model trained before the first month and never retrained. This is how a
      model saved once and used for months behaves.
    * Both are scored on the same samples against the naive forecast "price stays the same".

Why origin-month: a forecast issued on day D can only use a model trained on data known by D. Grouping by
the month the forecast is issued in (not the month it lands in) keeps that true for every sample.

"Better" and "worse" are not eyeballed. The difference in total absolute error is bootstrapped over calendar
weeks (days inside a week are correlated, so resampling single days would overstate certainty). A model is
called better only when the 95% interval for its improvement lies above zero. These intervals describe
sampling noise inside the tested period; they cannot promise the market will behave the same way later.

Nothing is tuned on the test months. Only files under data/historical/ml are written.
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import calibration as cal
from . import forecast as fc

N_BOOT = 2000
MIN_BLOCKS = 8             # fewer than 8 calendar weeks of test data: no verdict
MIN_MONTH_ROWS = 30        # a month with fewer test rows is not counted as "beaten" or "lost"
MIN_TRAIN_SAMPLES = 1000   # a fold needs at least this many training samples ...
MIN_TRAIN_SPAN_DAYS = 90   # ... spread over at least this many days (the 28-day lag features need history)
SUPPORT_SHARE = 0.6        # a crop is SUPPORTED only if it beat naive in >= 60% of months AND the interval is above 0


# ---------------------------------------------------------------------------------------- folds
def add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def fold_starts(first: date, last: date, step_months: int = 1) -> list[date]:
    if step_months < 1:
        raise ValueError("step_months must be at least 1")
    starts, d = [], date(first.year, first.month, 1)
    while d <= last:
        starts.append(d)
        d = add_months(d, step_months)
    return starts


def make_folds(samples: pd.DataFrame, starts: list[date], last_origin: date | None = None):
    """Yield (start, end_exclusive, train, test) per fold.

    train: samples whose latest possible target day is before `start` (everything known when the month begins).
    test:  samples with a known target whose origin day lies in [start, next start).
    """
    has = samples["target_day"] >= 0
    for i, start in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else None
        s = fc.to_day(start)
        test_mask = has & (samples["origin_day"] >= s)
        if nxt is not None:
            test_mask &= samples["origin_day"] < fc.to_day(nxt)
        if last_origin is not None:
            test_mask &= samples["origin_day"] <= fc.to_day(last_origin)
        train = samples[has & (samples["latest_target_day"] < s)]
        yield start, nxt, train.reset_index(drop=True), samples[test_mask].reset_index(drop=True)


# ----------------------------------------------------------------------------------- statistics
def _block_ratio(blocks: np.ndarray, num: np.ndarray, den: np.ndarray, rng, n_boot: int):
    """sum(num)/sum(den) with a 95% interval from resampling whole blocks (calendar weeks)."""
    g = pd.DataFrame({"b": blocks, "n": num, "d": den}).groupby("b").sum()
    n_arr, d_arr = g["n"].to_numpy(float), g["d"].to_numpy(float)
    if d_arr.sum() <= 0:
        return None, None, None, len(g)
    point = float(n_arr.sum() / d_arr.sum())
    if len(g) < MIN_BLOCKS:
        return point, None, None, len(g)
    idx = rng.integers(0, len(g), size=(n_boot, len(g)))
    ratios = n_arr[idx].sum(axis=1) / np.maximum(d_arr[idx].sum(axis=1), 1e-12)
    lo, hi = np.percentile(ratios, [2.5, 97.5])
    return point, float(lo), float(hi), len(g)


def compare(actual, pred_a, pred_b, origin_day, *, seed: int = 0, n_boot: int = N_BOOT) -> dict:
    """How much lower is A's absolute error than B's? improvement = 1 - sum|A err| / sum|B err| (positive: A better)."""
    actual, pred_a, pred_b = (np.asarray(x, dtype=float) for x in (actual, pred_a, pred_b))
    blocks = (np.asarray(origin_day, dtype=np.int64) // 7)
    rng = np.random.default_rng(seed)
    ratio, lo, hi, n_blocks = _block_ratio(blocks, np.abs(pred_a - actual), np.abs(pred_b - actual), rng, n_boot)
    out = {"n": int(len(actual)), "weeks": int(n_blocks), "mae_a": float(np.mean(np.abs(pred_a - actual))),
           "mae_b": float(np.mean(np.abs(pred_b - actual)))}
    if ratio is None:
        return {**out, "improvement_pct": None, "ci_low_pct": None, "ci_high_pct": None, "verdict": "NO DATA"}
    out["improvement_pct"] = (1 - ratio) * 100
    if lo is None:
        return {**out, "ci_low_pct": None, "ci_high_pct": None,
                "verdict": f"TOO FEW WEEKS TO JUDGE ({n_blocks} < {MIN_BLOCKS})"}
    out["ci_low_pct"], out["ci_high_pct"] = (1 - hi) * 100, (1 - lo) * 100   # ratio and improvement run opposite ways
    out["verdict"] = ("BETTER" if out["ci_low_pct"] > 0 else "WORSE" if out["ci_high_pct"] < 0
                      else "NOT DISTINGUISHABLE")
    return out


def direction(actual, pred, last, origin_day, *, seed: int = 0, n_boot: int = N_BOOT) -> dict:
    """Share of clearly moving samples (>=1%) where the forecast got the direction right, with a 95% interval."""
    actual, pred, last = (np.asarray(x, dtype=float) for x in (actual, pred, last))
    moved = np.abs(actual / last - 1) >= 0.01
    if not moved.any():
        return {"n_moved": 0, "accuracy_pct": None, "ci_low_pct": None, "ci_high_pct": None, "verdict": "NO DATA"}
    hit = (np.sign(pred - last) == np.sign(actual - last)) & moved
    blocks = np.asarray(origin_day, dtype=np.int64) // 7
    rng = np.random.default_rng(seed)
    acc, lo, hi, n_blocks = _block_ratio(blocks, hit.astype(float), moved.astype(float), rng, n_boot)
    res = {"n_moved": int(moved.sum()), "accuracy_pct": acc * 100,
           "ci_low_pct": None if lo is None else lo * 100, "ci_high_pct": None if hi is None else hi * 100}
    res["verdict"] = ("TOO FEW WEEKS TO JUDGE" if lo is None else
                      "ABOVE CHANCE" if lo > 0.5 else "BELOW CHANCE" if hi < 0.5 else "NOT DISTINGUISHABLE FROM CHANCE")
    return res


# ------------------------------------------------------------------------------------------ run
def run_walkforward(ml_dir: Path, first_test: date, step_months: int = 1, horizon: int = 7,
                    last_test: date | None = None, n_boot: int = N_BOOT, progress=print) -> dict:
    src = ml_dir / "training_dataset.csv"
    if not src.exists():
        raise FileNotFoundError(f"{src} not found; run `python -m scripts.historical_data prepare-ml` first")
    daily = fc.load_daily(src)
    samples = fc.make_features(daily, horizon)
    data_last = fc.from_day(int(daily["day"].max()))
    end = min(last_test, data_last) if last_test else data_last
    starts = fold_starts(first_test, end, step_months)
    if not starts:
        raise ValueError(f"no fold starts on or before {end}; choose an earlier --first-test")

    folds, parts, skipped = [], [], []
    stale_bundle, t0, fits = None, time.time(), 0
    for i, (start, nxt, train, test) in enumerate(make_folds(samples, starts, end)):
        tag = f"fold {i + 1}/{len(starts)} {start:%Y-%m}"
        span = int(train["origin_day"].max() - train["origin_day"].min()) if len(train) else 0
        why = ("no test samples" if len(test) == 0 else
               f"only {len(train)} training samples (need {MIN_TRAIN_SAMPLES})" if len(train) < MIN_TRAIN_SAMPLES else
               f"training history spans only {span} days (need {MIN_TRAIN_SPAN_DAYS})" if span < MIN_TRAIN_SPAN_DAYS else None)
        t1 = time.time()
        if why is None:
            try:
                bundle = fc.fit(train)
            except ValueError as exc:                    # e.g. a feature that is empty in this training window
                why = f"model could not be fitted ({str(exc)[:80]})"
        if why is not None:
            skipped.append({"start": start.isoformat(), "reason": why})
            progress(f"  {tag}: skipped ({why})")
            continue
        fits += 1
        if stale_bundle is None:
            stale_bundle = bundle                         # trained before the first tested month, never refreshed
        pr, ps = fc.predict_frame(bundle, test), fc.predict_frame(stale_bundle, test)
        keep = test[fc.KEYS + ["origin_day", "target_day", "last_price", "target_price", "mean30"]].copy()
        keep["fold"] = start.isoformat()
        for col, frame in (("r", pr), ("s", ps)):
            keep[f"pred_{col}"], keep[f"p10_{col}"], keep[f"p90_{col}"] = (
                frame["predicted_price"].to_numpy(), frame["p10"].to_numpy(), frame["p90"].to_numpy())
        parts.append(keep)
        folds.append({"start": start.isoformat(), "trained_through": fc.from_day(int(train["target_day"].max())).isoformat(),
                      "n_train": int(len(train)), "n_test": int(len(test)),
                      "retrained_mae": float(np.mean(np.abs(pr["predicted_price"] - test["target_price"]))),
                      "naive_mae": float(np.mean(np.abs(test["last_price"] - test["target_price"])))})
        per_fit = (time.time() - t1)
        progress(f"  {tag}: train={len(train):,} test={len(test):,} fit={per_fit:.0f}s "
                 f"(~{per_fit * (len(starts) - i - 1) / 60:.1f} min left)")
    if not parts:
        raise ValueError("no usable folds: not enough training data before --first-test, or no test data after it")

    pool = pd.concat(parts, ignore_index=True)
    rep = _summarise(pool, folds, skipped, step_months, horizon, data_last, n_boot)
    rep["calibration"] = cal.backtest(pool, n_boot=min(n_boot, cal.N_BOOT))
    out = pool.copy()
    out["origin_date"] = [fc.from_day(d).isoformat() for d in out.pop("origin_day")]
    out["target_date"] = [fc.from_day(d).isoformat() for d in out.pop("target_day")]
    out.rename(columns={"target_price": "actual_price", "last_price": "naive_pred"}).drop(columns="mean30") \
        .round(2).to_csv(ml_dir / "walkforward_predictions.csv", index=False)
    rep["seconds"] = round(time.time() - t0)
    (ml_dir / "walkforward_report.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    (ml_dir / "walkforward_report.md").write_text(render_markdown(rep), encoding="utf-8")
    return rep


def _summarise(pool, folds, skipped, step_months, horizon, data_last, n_boot) -> dict:
    a, last, o = pool["target_price"], pool["last_price"], pool["origin_day"]
    months = pd.to_datetime(o, unit="D").dt.strftime("%Y-%m")
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "horizon_days": horizon,
           "retrain_every_months": step_months, "data_last_day": data_last.isoformat(),
           "first_test": folds[0]["start"], "stale_model_trained_through": folds[0]["trained_through"],
           "n_forecasts": int(len(pool)), "n_folds": len(folds),
           "skipped_folds": skipped, "folds": folds}
    rep["overall"] = {
        "retrained_vs_naive": compare(a, pool["pred_r"], last, o, n_boot=n_boot),
        "stale_vs_naive": compare(a, pool["pred_s"], last, o, n_boot=n_boot),
        "retrained_vs_stale": compare(a, pool["pred_r"], pool["pred_s"], o, n_boot=n_boot),
        "direction_retrained": direction(a, pool["pred_r"], last, o, n_boot=n_boot),
        "direction_stale": direction(a, pool["pred_s"], last, o, n_boot=n_boot),
        "range_coverage_retrained_pct": float(np.mean((a >= pool["p10_r"]) & (a <= pool["p90_r"])) * 100),
        "range_coverage_stale_pct": float(np.mean((a >= pool["p10_s"]) & (a <= pool["p90_s"])) * 100),
    }

    def mae(x, y):
        return float(np.mean(np.abs(np.asarray(x) - np.asarray(y))))
    rep["by_month"] = {m: {"n": int(len(g)), "retrained_mae": mae(g["pred_r"], g["target_price"]),
                           "stale_mae": mae(g["pred_s"], g["target_price"]),
                           "naive_mae": mae(g["last_price"], g["target_price"])}
                       for m, g in pool.groupby(months)}
    rep["by_commodity"] = {}
    for c, g in pool.groupby("commodity"):
        gm = pd.to_datetime(g["origin_day"], unit="D").dt.strftime("%Y-%m")
        beaten = total = 0
        for _, h in g.groupby(gm):
            if len(h) < MIN_MONTH_ROWS:
                continue
            total += 1
            beaten += int(mae(h["pred_r"], h["target_price"]) < mae(h["last_price"], h["target_price"]))
        cmp_ = compare(g["target_price"], g["pred_r"], g["last_price"], g["origin_day"], n_boot=n_boot)
        share = beaten / total if total else 0.0
        supported = cmp_["verdict"] == "BETTER" and share >= SUPPORT_SHARE
        rep["by_commodity"][c] = {
            **cmp_, "months_beaten": beaten, "months_counted": total,
            "decision": ("SUPPORTED: beat 'price stays the same'" if supported else
                         "WORSE than 'price stays the same'" if cmp_["verdict"] == "WORSE" else
                         "NOT SUPPORTED: no proven edge over 'price stays the same'")}
    return rep


def _render_calibration(c: dict) -> list[str]:
    L = ["", "## Price range (10-90%) calibration", ""]
    if not c.get("n"):
        return L + [f"{c['verdict']}.", ""]
    L += [f"Each month's range is widened or narrowed using only outcomes already known before that month "
          f"(last {c['window_days']} days, per crop). Target coverage {c['target_pct']:.0f}%; "
          f"{c['folds_calibrated']} of {c['folds_total']} months had enough earlier outcomes to calibrate.", "",
          f"- **Before:** the raw range held the real price {c['raw_coverage_pct']:.1f}% of the time",
          f"- **After:** {c['calibrated_coverage_pct']:.1f}%"
          + ("" if c["ci_low_pct"] is None else f" (95% interval {c['ci_low_pct']:.1f}% to {c['ci_high_pct']:.1f}%)")
          + f" on {c['n']:,} forecasts: **{c['verdict']}**",
          f"- **Cost:** average range width goes from {c['raw_width_pct']:.1f}% to {c['calibrated_width_pct']:.1f}% of the price",
          "", "| Crop | n | Raw coverage | Calibrated coverage | Width before to after | Verdict |", "|---|---:|---:|---:|---|---|"]
    for k, v in c["by_commodity"].items():
        L.append(f"| {k} | {v['n']:,} | {v['raw_coverage_pct']:.0f}% | {v['calibrated_coverage_pct']:.0f}% | "
                 f"{v['raw_width_pct']:.1f}% to {v['calibrated_width_pct']:.1f}% | {v['verdict']} |")
    L += ["", "| Month | n | Raw coverage | Calibrated coverage |", "|---|---:|---:|---:|"]
    for k, v in c["by_month"].items():
        L.append(f"| {k[:7]} | {v['n']:,} | {v['raw_coverage_pct']:.0f}% | {v['calibrated_coverage_pct']:.0f}% |")
    return L + [""]


# --------------------------------------------------------------------------------------- report
def _ci(r: dict) -> str:
    if r.get("improvement_pct") is None:
        return "n/a"
    if r.get("ci_low_pct") is None:
        return f"{r['improvement_pct']:+.1f}% (no interval)"
    return f"{r['improvement_pct']:+.1f}% (95% interval {r['ci_low_pct']:+.1f}% to {r['ci_high_pct']:+.1f}%)"


def render_markdown(rep: dict) -> str:
    o = rep["overall"]
    L = ["# MandiLens walk-forward backtest", "",
         f"Generated {rep['generated']}. Horizon about {rep['horizon_days']} days. {rep['n_forecasts']:,} forecasts over "
         f"{rep['n_folds']} fold(s) from {rep['first_test']}; data ends {rep['data_last_day']}. "
         f"Retrained every {rep['retrain_every_months']} month(s).", "",
         "Each month's forecasts come from a model trained only on data known before that month began. "
         f"'Never retrained' is the single model trained before the first tested month (data through "
         f"{rep['stale_model_trained_through']}) and never refreshed. "
         "Improvement = how much lower the total error is than the comparison (positive = better).", "",
         "## Answers", "",
         f"- **Retrained monthly vs 'price stays the same':** {_ci(o['retrained_vs_naive'])}: **{o['retrained_vs_naive']['verdict']}**",
         f"- **Never retrained vs 'price stays the same':** {_ci(o['stale_vs_naive'])}: **{o['stale_vs_naive']['verdict']}**",
         f"- **Does retraining help (retrained vs never retrained)?** {_ci(o['retrained_vs_stale'])}: **{o['retrained_vs_stale']['verdict']}**"]
    for k, label in (("direction_retrained", "retrained"), ("direction_stale", "never retrained")):
        d = o[k]
        if d.get("accuracy_pct") is not None:
            ci = "" if d["ci_low_pct"] is None else f" (95% interval {d['ci_low_pct']:.1f}% to {d['ci_high_pct']:.1f}%)"
            L.append(f"- **Direction ({label}):** right {d['accuracy_pct']:.1f}%{ci} on {d['n_moved']:,} clear moves: "
                     f"**{d['verdict']}**")
    L += [f"- **10-90% range coverage:** {o['range_coverage_retrained_pct']:.0f}% retrained, "
          f"{o['range_coverage_stale_pct']:.0f}% never retrained (a calibrated range gives about 80%)", "",
          "## By month the forecast was issued", "",
          "| Month | n | Retrained MAE | Never-retrained MAE | Naive MAE | Retrained vs naive |", "|---|---:|---:|---:|---:|---:|"]
    for m, v in rep["by_month"].items():
        L.append(f"| {m} | {v['n']:,} | {v['retrained_mae']:.0f} | {v['stale_mae']:.0f} | {v['naive_mae']:.0f} | "
                 f"{(1 - v['retrained_mae'] / v['naive_mae']) * 100:+.1f}% |")
    L += ["", "## By commodity (retrained model)", "",
          "| Commodity | n | Retrained MAE | Naive MAE | Improvement | Months beaten | Decision |", "|---|---:|---:|---:|---|---:|---|"]
    for c, v in rep["by_commodity"].items():
        L.append(f"| {c} | {v['n']:,} | {v['mae_a']:.0f} | {v['mae_b']:.0f} | {_ci(v)} | "
                 f"{v['months_beaten']} of {v['months_counted']} | {v['decision']} |")
    L += _render_calibration(rep["calibration"]) if "calibration" in rep else []
    if rep["skipped_folds"]:
        L += ["", "Skipped folds: " + "; ".join(f"{s['start']} ({s['reason']})" for s in rep["skipped_folds"])]
    L += ["", "> A commodity is SUPPORTED only if its 95% interval is above zero AND it beat 'price stays the same' in at "
          f"least {int(SUPPORT_SHARE * 100)}% of months. Intervals resample calendar weeks and describe noise inside this "
          "period only; a regime change (for example a harvest-season turn) can still break any model.",
          "> Nothing was filled or interpolated. No test month was used for training or tuning.", ""]
    return "\n".join(L)
