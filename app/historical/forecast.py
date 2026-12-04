"""Train a price-forecasting model on the historical CSVs and test it on data it never saw.

Input:   data/historical/ml/training_dataset.csv   (written by `historical_data prepare-ml`)
Output:  data/historical/ml/forecast_report.md / .json, backtest_predictions_<date>.csv,
         models/final.joblib, forecasts_latest.csv

What is predicted
    The modal price (Rs/quintal) of a commodity in a market, `horizon` days after its latest report
    (default 7). One "series" = (commodity, district, market); when a market reports several varieties
    or grades on a day, the daily price is their mean (a simplification, stated in the report).
    The model predicts log(price_then / price_now), so it learns CHANGES rather than levels, and every
    prediction is anchored on the last known price.

Honest testing
    * Samples are split by TARGET date: nothing whose target could fall on/after `test_from` is used for
      training, and every feature of a sample uses only reports dated on/before its origin day, so no
      future information reaches the model. (tests/test_forecast.py proves both.)
    * The model is always compared with two naive baselines: "price stays as it was" and "30-day mean".
      A model that cannot beat "price stays as it was" has learned nothing useful, and the report says so.
    * Nothing is tuned on the test period.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

EPOCH = date(1970, 1, 1)
BASE_NUM = ["log_last", "ret_vs_mean7", "ret_vs_mean30", "ret_vs_lag7", "ret_vs_lag28", "cv30", "n30",
            "gap_days", "rel_state7", "state_mom", "t_month", "t_dow", "t_sin", "t_cos"]
# msp_gap: log(price / MSP in force on the origin day; NaN when the crop/date has no MSP, e.g. Maize)
# rel_dist7 / dist_mom: the market vs the mean of its district, and the district's own 30-day momentum
EXTRA_NUM = ["msp_gap", "rel_dist7", "dist_mom"]
NUM_FEATURES = BASE_NUM + EXTRA_NUM
CAT_FEATURES = ["commodity", "district"]
FEATURES = NUM_FEATURES + CAT_FEATURES
KEYS = ["commodity", "district", "market"]
MAX_LAG_AGE = 14          # a "price 7 days ago" older than this many days is treated as unknown
MIN_TEST_ROWS = 300       # below this, or fewer than MIN_TEST_DAYS distinct dates, no verdict is given
MIN_TEST_DAYS = 7


def to_day(d: date) -> int:
    return (d - EPOCH).days


def from_day(n: int) -> date:
    return EPOCH + timedelta(days=int(n))


# ------------------------------------------------------------------------------------------ data
def load_daily(path: Path) -> pd.DataFrame:
    """One row per series and day: the mean modal price over that day's varieties/grades."""
    df = pd.read_csv(path, usecols=["date", "district", "market", "commodity", "modal_price"], dtype=str)
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d", errors="coerce")
    df["price"] = pd.to_numeric(df["modal_price"], errors="coerce")
    df = df.dropna(subset=["date", "price"])
    df = df[df["price"] > 0]
    for c in KEYS:
        df[c] = df[c].str.strip()
    daily = df.groupby(KEYS + ["date"], as_index=False, sort=True)["price"].mean()
    daily["day"] = daily["date"].values.astype("datetime64[D]").astype(np.int64)
    return daily.drop(columns=["date"])


def _group_index(daily: pd.DataFrame, cols: list[str]) -> dict:
    """Per group: sorted days and prefix sums of the group's mean price per day (mean over its markets)."""
    out = {}
    for key, g in daily.groupby(cols):
        s = g.groupby("day")["price"].mean().sort_index()
        out[key] = (s.index.values.astype(np.int64), np.concatenate([[0.0], np.cumsum(s.values)]))
    return out


def _window_means(idx: tuple, days: np.ndarray):
    """Mean over the 7 and 30 days ending on each origin day (days always includes the group's own days)."""
    g_days, g_cs = idx
    hi = np.searchsorted(g_days, days, "right")
    m7 = (g_cs[hi] - g_cs[np.searchsorted(g_days, days - 6, "left")]) / np.maximum(
        hi - np.searchsorted(g_days, days - 6, "left"), 1)
    m30 = (g_cs[hi] - g_cs[np.searchsorted(g_days, days - 29, "left")]) / np.maximum(
        hi - np.searchsorted(g_days, days - 29, "left"), 1)
    return m7, m30


def _msp_for(commodity: str, days: np.ndarray, table) -> np.ndarray:
    """MSP in force on each origin day (NaN where the crop or date has no MSP)."""
    out = np.full(len(days), np.nan)
    if table is None:
        return out
    for e in sorted(table._by_commodity.get(commodity, ()), key=lambda e: e.applies_from):
        out[(days >= to_day(e.applies_from)) & (days <= to_day(e.applies_to))] = float(e.msp)
    return out


def _builtin_msp_table():
    try:
        from ..services.msp import MspTable, builtin_entries
        return MspTable(builtin_entries())
    except Exception:  # noqa: BLE001 - MSP is optional; without it msp_gap is simply NaN
        return None


# -------------------------------------------------------------------------------------- features
def make_features(daily: pd.DataFrame, horizon: int = 7, tol: int = 1) -> pd.DataFrame:
    """One row per (series, origin day). Every feature uses only reports dated <= the origin day.
    `target_*` columns hold the price reported ~`horizon` days later (NaN when there is none)."""
    if horizon <= tol:
        raise ValueError("horizon must be larger than the matching tolerance")
    state = _group_index(daily, ["commodity"])
    district = _group_index(daily, ["commodity", "district"])
    msp_table = _builtin_msp_table()
    frames = []
    for (commodity, district_name, market), g in daily.groupby(KEYS, sort=False):
        g = g.sort_values("day")
        days = g["day"].values.astype(np.int64)
        p = g["price"].values.astype(float)
        n = len(days)
        idx = np.arange(n)
        cs = np.concatenate([[0.0], np.cumsum(p)])
        cs2 = np.concatenate([[0.0], np.cumsum(p * p)])

        j7 = np.searchsorted(days, days - 6, "left")
        j30 = np.searchsorted(days, days - 29, "left")
        n7, n30 = idx + 1 - j7, idx + 1 - j30
        mean7 = (cs[idx + 1] - cs[j7]) / n7
        mean30 = (cs[idx + 1] - cs[j30]) / n30
        var30 = np.maximum((cs2[idx + 1] - cs2[j30]) / n30 - mean30 ** 2, 0.0)
        cv30 = np.where(n30 >= 3, np.sqrt(var30) / mean30, np.nan)

        def asof(back: int) -> np.ndarray:
            k = np.searchsorted(days, days - back, "right") - 1
            kc = np.clip(k, 0, n - 1)
            ok = (k >= 0) & ((days - back) - days[kc] <= MAX_LAG_AGE)
            return np.where(ok, p[kc], np.nan)

        lag7, lag28 = asof(7), asof(28)
        gap = np.concatenate([[np.nan], np.diff(days).astype(float)])

        state7, state30 = _window_means(state[(commodity,)] if (commodity,) in state else state[commodity], days)
        dist7, dist30 = _window_means(district[(commodity, district_name)], days)
        msp = _msp_for(commodity, days, msp_table)

        tgt = days + horizon
        a = np.searchsorted(days, tgt, "left")
        lo, hi = np.clip(a - 1, 0, n - 1), np.clip(a, 0, n - 1)
        dlo, dhi = np.abs(days[lo] - tgt), np.abs(days[hi] - tgt)
        pick = np.where(dlo <= dhi, lo, hi)
        ok = np.minimum(dlo, dhi) <= tol
        target_price = np.where(ok, p[pick], np.nan)
        target_day = np.where(ok, days[pick], -1)

        t_dt = pd.to_datetime(tgt, unit="D")
        frames.append(pd.DataFrame({
            "commodity": commodity, "district": district_name, "market": market,
            "origin_day": days, "last_price": p, "latest_target_day": tgt + tol,
            "target_day": target_day, "target_price": target_price,
            "log_last": np.log(p), "ret_vs_mean7": np.log(p / mean7), "ret_vs_mean30": np.log(p / mean30),
            "ret_vs_lag7": np.log(p / lag7), "ret_vs_lag28": np.log(p / lag28), "cv30": cv30,
            "n30": n30.astype(float), "gap_days": gap,
            "rel_state7": np.log(p / state7), "state_mom": np.log(state7 / state30),
            "msp_gap": np.log(p / msp), "rel_dist7": np.log(p / dist7), "dist_mom": np.log(dist7 / dist30),
            "t_month": t_dt.month.values.astype(float), "t_dow": t_dt.dayofweek.values.astype(float),
            "t_sin": np.sin(2 * np.pi * t_dt.dayofyear.values / 365.25),
            "t_cos": np.cos(2 * np.pi * t_dt.dayofyear.values / 365.25),
            "mean30": mean30,
        }))
    if not frames:
        return pd.DataFrame(columns=KEYS + ["origin_day", "last_price", "latest_target_day", "target_day",
                                     "target_price", *FEATURES])
    out = pd.concat(frames, ignore_index=True)
    out["y"] = np.log(out["target_price"] / out["last_price"])
    return out


def split_by_target(samples: pd.DataFrame, test_from: date, test_to: date | None = None):
    """Train: samples whose every possible target day lies before test_from, so the choice of training
    rows never depends on whether the held-out period has data. Test: targets on/after test_from."""
    has = samples["target_day"] >= 0
    train = samples[has & (samples["latest_target_day"] < to_day(test_from))]
    test = samples[has & (samples["target_day"] >= to_day(test_from))]
    if test_to is not None:
        test = test[test["target_day"] <= to_day(test_to)]
    return train.reset_index(drop=True), test.reset_index(drop=True)


# ----------------------------------------------------------------------------------------- model
def _encode(df: pd.DataFrame, encoder, num_features: list[str]) -> np.ndarray:
    cat = encoder.transform(df[CAT_FEATURES])
    return np.column_stack([df[num_features].to_numpy(dtype=float), cat])


def fit(train: pd.DataFrame, seed: int = 0, num_features: list[str] | None = None) -> dict:
    """Three gradient-boosting models: median (the forecast) and 10% / 90% (the likely range)."""
    from sklearn.ensemble import HistGradientBoostingRegressor
    from sklearn.preprocessing import OrdinalEncoder

    if len(train) < 100:
        raise ValueError(f"only {len(train)} training samples; need at least 100")
    enc = OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=np.nan)
    enc.fit(train[CAT_FEATURES])
    nf = list(num_features or NUM_FEATURES)
    X = _encode(train, enc, nf)
    mask = [False] * len(nf) + [True] * len(CAT_FEATURES)
    models = {}
    for name, q in (("q50", 0.5), ("q10", 0.1), ("q90", 0.9)):
        models[name] = HistGradientBoostingRegressor(
            loss="quantile", quantile=q, max_iter=250, learning_rate=0.05, max_leaf_nodes=31,
            min_samples_leaf=50, l2_regularization=1.0, categorical_features=mask, random_state=seed,
        ).fit(X, train["y"].to_numpy())
    return {"models": models, "encoder": enc, "n_train": int(len(train)), "num_features": nf}


def predict_frame(bundle: dict, df: pd.DataFrame) -> pd.DataFrame:
    """Add predicted_price, p10, p90 (Rs/quintal) to a copy of df."""
    X = _encode(df, bundle["encoder"], bundle.get("num_features", BASE_NUM))  # old models used prices only
    raw = np.column_stack([bundle["models"][k].predict(X) for k in ("q10", "q50", "q90")])
    raw.sort(axis=1)  # quantile heads can cross; keep p10 <= median <= p90
    last = df["last_price"].to_numpy()
    out = df.copy()
    out["p10"], out["predicted_price"], out["p90"] = (last * np.exp(raw[:, i]) for i in range(3))
    return out


# --------------------------------------------------------------------------------------- metrics
def score(actual, pred, last) -> dict:
    actual, pred, last = (np.asarray(x, dtype=float) for x in (actual, pred, last))
    err = pred - actual
    moved = np.abs(actual / last - 1) >= 0.01
    dir_ok = np.sign(pred - last) == np.sign(actual - last)
    no_direction = bool(np.all(pred == last))  # "price stays the same" never predicts a direction
    return {"n": int(len(actual)), "mae": float(np.mean(np.abs(err))), "rmse": float(np.sqrt(np.mean(err ** 2))),
            "mape_pct": float(np.mean(np.abs(err) / actual) * 100),
            "direction_acc_pct": (None if no_direction or not moved.any() else float(np.mean(dir_ok[moved]) * 100)),
            "n_moved": int(moved.sum())}


def evaluate(test_pred: pd.DataFrame) -> dict:
    t = test_pred
    res = {"n_test": int(len(t)), "test_dates": int(t["target_day"].nunique()),
           "test_from": from_day(t["target_day"].min()).isoformat() if len(t) else None,
           "test_to": from_day(t["target_day"].max()).isoformat() if len(t) else None}
    if not len(t):
        return {**res, "verdict": "NO TEST DATA: no sample has a target inside the test window."}
    a, last = t["target_price"], t["last_price"]
    res["model"] = score(a, t["predicted_price"], last)
    res["naive_last_price"] = score(a, last, last)
    res["naive_mean30"] = score(a, t["mean30"], last)
    res["interval_coverage_pct"] = float(np.mean((a >= t["p10"]) & (a <= t["p90"])) * 100)
    res["improvement_vs_naive_mae_pct"] = float((1 - res["model"]["mae"] / res["naive_last_price"]["mae"]) * 100)
    per = {}
    for c, g in t.groupby("commodity"):
        per[c] = {"model": score(g["target_price"], g["predicted_price"], g["last_price"]),
                  "naive_last_price": score(g["target_price"], g["last_price"], g["last_price"])}
    res["per_commodity"] = per
    months = pd.to_datetime(t["target_day"], unit="D").dt.strftime("%Y-%m")
    res["per_month"] = {m: {"model": score(g["target_price"], g["predicted_price"], g["last_price"]),
                            "naive_last_price": score(g["target_price"], g["last_price"], g["last_price"])}
                        for m, g in t.groupby(months)}
    imp = res["improvement_vs_naive_mae_pct"]
    if res["n_test"] < MIN_TEST_ROWS or res["test_dates"] < MIN_TEST_DAYS:
        res["verdict"] = (f"TOO SMALL TO JUDGE: only {res['n_test']} test rows on {res['test_dates']} date(s). "
                          f"Treat these numbers as a smoke test, not as proof of accuracy.")
    elif imp > 3:
        res["verdict"] = f"BETTER than 'price stays the same': MAE is {imp:.1f}% lower."
    elif imp >= -3:
        res["verdict"] = "ABOUT THE SAME as 'price stays the same' (within 3%). No evidence it adds skill."
    else:
        res["verdict"] = f"WORSE than 'price stays the same': MAE is {-imp:.1f}% higher. Do not rely on it."
    return res


def _compare_prices_only(train: pd.DataFrame, test: pd.DataFrame) -> dict | None:
    """Same split, same model, but WITHOUT the MSP/district features: shows what those features add."""
    if len(test) == 0:
        return None
    return evaluate(predict_frame(fit(train, num_features=BASE_NUM), test))


def backtest_one(samples: pd.DataFrame, test_from: date, out_dir: Path | None = None,
                 compare: bool = True) -> dict:
    train, test = split_by_target(samples, test_from)
    if len(train) == 0:
        return {"test_from": test_from.isoformat(), "error": "no training samples before test_from"}
    bundle = fit(train)
    last_train = from_day(train["target_day"].max()).isoformat()
    if len(test) == 0:
        return {"test_from": test_from.isoformat(), "n_train": len(train), "trained_through": last_train,
                **evaluate(test)}
    pred = predict_frame(bundle, test)
    res = {"test_from": test_from.isoformat(), "n_train": int(len(train)), "trained_through": last_train,
           **evaluate(pred)}
    if compare:
        res["prices_only"] = _compare_prices_only(train, test)
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        keep = pred[KEYS + ["origin_day", "target_day", "last_price", "target_price", "predicted_price", "p10", "p90"]].copy()
        keep["origin_date"] = [from_day(d).isoformat() for d in keep.pop("origin_day")]
        keep["target_date"] = [from_day(d).isoformat() for d in keep.pop("target_day")]
        keep = keep.rename(columns={"target_price": "actual_price"}).round(2)
        path = out_dir / f"backtest_predictions_{test_from.isoformat()}.csv"
        keep.to_csv(path, index=False)
        res["predictions_file"] = str(path)
    return res


def run_backtest(ml_dir: Path, test_from: date, wide_from: date | None, horizon: int = 7) -> dict:
    src = ml_dir / "training_dataset.csv"
    if not src.exists():
        raise FileNotFoundError(f"{src} not found; run `python -m scripts.historical_data prepare-ml` first")
    daily = load_daily(src)
    samples = make_features(daily, horizon)
    report = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "horizon_days": horizon,
              "data_last_day": from_day(daily["day"].max()).isoformat(), "n_series": int(daily.groupby(KEYS).ngroups),
              "n_samples": int((samples["target_day"] >= 0).sum()),
              "main": backtest_one(samples, test_from, ml_dir)}
    if wide_from is not None and wide_from < test_from:
        report["wider_check"] = backtest_one(samples, wide_from, ml_dir)
    (ml_dir / "forecast_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (ml_dir / "forecast_report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def train_final(ml_dir: Path, horizon: int = 7, before: date | None = None, prices_only: bool = False) -> Path:
    """Delete any previously saved model, then train a new one. With `before`, only samples whose every
    possible target day is earlier than that date are used, so the data from `before` onward stays unseen."""
    import joblib

    path = ml_dir / "models" / "final.joblib"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    daily = load_daily(ml_dir / "training_dataset.csv")
    samples = make_features(daily, horizon)
    train = samples[samples["target_day"] >= 0]
    if before is not None:
        train = train[train["latest_target_day"] < to_day(before)]
    train = train.reset_index(drop=True)
    bundle = fit(train, num_features=BASE_NUM if prices_only else NUM_FEATURES)
    bundle.update({"horizon": horizon, "features": bundle["num_features"] + CAT_FEATURES,
                   "trained_through": from_day(train["target_day"].max()).isoformat(),
                   "trained_before": before.isoformat() if before else None,
                   "created": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    joblib.dump(bundle, path)
    return path


def evaluate_saved(ml_dir: Path, test_from: date | None = None, model_path: Path | None = None) -> dict:
    """Score the SAVED model on data from `test_from` onward. Refuses to run if that data overlaps what
    the model was trained on (a model trained on all data cannot be tested honestly)."""
    import joblib

    path = model_path or ml_dir / "models" / "final.joblib"
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `python -m scripts.forecast train-final --before 2026-11-01`")
    bundle = joblib.load(path)
    trained_before = bundle.get("trained_before")
    if not trained_before:
        raise ValueError("this saved model was trained on ALL data, so it cannot be tested honestly. "
                         "Retrain with `train-final --before YYYY-MM-DD` first.")
    cut = date.fromisoformat(trained_before)
    test_from = test_from or cut
    if test_from < cut:
        raise ValueError(f"test start {test_from} is earlier than the model's training cut-off {cut}: "
                         f"that data was used for training")
    daily = load_daily(ml_dir / "training_dataset.csv")
    samples = make_features(daily, bundle["horizon"])
    train, test = split_by_target(samples, test_from)
    res = {"model_trained_before": trained_before, "trained_through": bundle["trained_through"],
           "n_train": bundle["n_train"], "test_from": test_from.isoformat(), **evaluate(predict_frame(bundle, test) if len(test) else test)}
    if len(test):
        if bundle.get("num_features", BASE_NUM) != BASE_NUM:
            res["prices_only"] = _compare_prices_only(train, test)
        pred = predict_frame(bundle, test)
        keep = pred[KEYS + ["origin_day", "target_day", "last_price", "target_price", "predicted_price", "p10", "p90"]].copy()
        keep["origin_date"] = [from_day(d).isoformat() for d in keep.pop("origin_day")]
        keep["target_date"] = [from_day(d).isoformat() for d in keep.pop("target_day")]
        out = ml_dir / f"saved_model_test_{test_from.isoformat()}.csv"
        keep.rename(columns={"target_price": "actual_price"}).round(2).to_csv(out, index=False)
        res["predictions_file"] = str(out)
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "horizon_days": bundle["horizon"],
           "data_last_day": from_day(int(daily["day"].max())).isoformat(),
           "n_series": int(daily.groupby(KEYS).ngroups), "n_samples": int((samples["target_day"] >= 0).sum()),
           "main": res}
    (ml_dir / "saved_model_test.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    (ml_dir / "saved_model_test.md").write_text(render_markdown(rep), encoding="utf-8")
    return rep


def forecast_latest(ml_dir: Path, max_age_days: int = 7, model_path: Path | None = None) -> tuple[pd.DataFrame, dict]:
    import joblib

    path = model_path or ml_dir / "models" / "final.joblib"
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `python -m scripts.forecast train-final` first")
    bundle = joblib.load(path)
    horizon = bundle["horizon"]
    daily = load_daily(ml_dir / "training_dataset.csv")
    samples = make_features(daily, horizon)
    data_end = int(daily["day"].max())
    latest = samples.sort_values("origin_day").groupby(KEYS, as_index=False, sort=False).tail(1)
    fresh = latest[latest["origin_day"] >= data_end - max_age_days].copy()
    info = {"model_trained_through": bundle["trained_through"], "horizon_days": horizon,
            "data_last_day": from_day(data_end).isoformat(), "series_total": int(len(latest)),
            "series_forecast": int(len(fresh)), "series_skipped_stale": int(len(latest) - len(fresh))}
    if fresh.empty:
        return fresh, info
    pred = predict_frame(bundle, fresh)
    out = pd.DataFrame({
        "commodity": pred["commodity"], "district": pred["district"], "market": pred["market"],
        "last_report_date": [from_day(d).isoformat() for d in pred["origin_day"]],
        "last_modal_price": pred["last_price"].round(0),
        "forecast_for_date": [from_day(d + horizon).isoformat() for d in pred["origin_day"]],
        "predicted_modal_price": pred["predicted_price"].round(0),
        "likely_low_p10": pred["p10"].round(0), "likely_high_p90": pred["p90"].round(0),
        "expected_change_pct": ((pred["predicted_price"] / pred["last_price"] - 1) * 100).round(2),
    }).sort_values(["commodity", "district", "market"]).reset_index(drop=True)
    out.to_csv(ml_dir / "forecasts_latest.csv", index=False)
    return out, info


# ---------------------------------------------------------------------------------------- report
def _row(name: str, m: dict) -> str:
    d = "n/a" if m["direction_acc_pct"] is None else f"{m['direction_acc_pct']:.0f}%"
    return f"| {name} | {m['mae']:.0f} | {m['rmse']:.0f} | {m['mape_pct']:.2f}% | {d} |"


def _section(title: str, r: dict) -> list[str]:
    lines = [f"## {title}", ""]
    if "error" in r:
        return lines + [f"Not run: {r['error']}", ""]
    lines += [f"- trained on {r['n_train']:,} samples whose target date is on or before {r.get('trained_through')}",
              f"- tested on targets from {r.get('test_from')} to {r.get('test_to')}: "
              f"**{r['n_test']:,} predictions on {r['test_dates']} date(s)**",
              f"- **verdict: {r['verdict']}**", ""]
    if "model" not in r:
        return lines
    lines += ["| Method | MAE (Rs/q) | RMSE | MAPE | Direction right |", "|---|---:|---:|---:|---:|",
              _row("Model", r["model"]), _row("Naive: price stays the same", r["naive_last_price"]),
              _row("Naive: 30-day mean", r["naive_mean30"]), "",
              f"- the model's 10-90% range contained the actual price {r['interval_coverage_pct']:.0f}% of the time "
              f"(a well-calibrated range gives about 80%)",
              f"- direction accuracy counts only samples whose price really moved by 1% or more "
              f"({r['model']['n_moved']:,} of {r['n_test']:,})", "",
              "| Commodity | n | Model MAE | Naive MAE | Model MAPE | Naive MAPE |", "|---|---:|---:|---:|---:|---:|"]
    for c, v in r["per_commodity"].items():
        lines.append(f"| {c} | {v['model']['n']} | {v['model']['mae']:.0f} | {v['naive_last_price']['mae']:.0f} | "
                     f"{v['model']['mape_pct']:.2f}% | {v['naive_last_price']['mape_pct']:.2f}% |")
    po = r.get("prices_only")
    if po and "model" in po:
        lines += ["", "**Do the MSP and district features help?** (same training data, same test period)", "",
                  "| Model | MAE (Rs/q) | RMSE | MAPE | Direction right |", "|---|---:|---:|---:|---:|",
                  _row("With MSP + district features", r["model"]), _row("Prices only (before)", po["model"]),
                  _row("Naive: price stays the same", r["naive_last_price"])]
        gain = (1 - r["model"]["mae"] / po["model"]["mae"]) * 100
        verdict = "an improvement" if gain > 0.5 else "no clear change" if gain > -0.5 else "worse"
        lines += ["", f"- adding them changed the average error by {gain:+.1f}% (positive = lower error): {verdict}"]
    if r.get("per_month"):
        lines += ["", "| Month | n | Model MAE | Naive MAE | Model MAPE | Naive MAPE |", "|---|---:|---:|---:|---:|---:|"]
        for m, v in r["per_month"].items():
            lines.append(f"| {m} | {v['model']['n']} | {v['model']['mae']:.0f} | {v['naive_last_price']['mae']:.0f} | "
                         f"{v['model']['mape_pct']:.2f}% | {v['naive_last_price']['mape_pct']:.2f}% |")
    return lines + [""]


def render_markdown(rep: dict) -> str:
    lines = ["# MandiLens forecast backtest", "",
             f"Generated {rep['generated']}. Horizon: about {rep['horizon_days']} days after a market's latest report. "
             f"Data ends {rep['data_last_day']}; {rep['n_series']:,} market series, {rep['n_samples']:,} samples.", ""]
    lines += _section("Main test (the held-out period you asked for)", rep["main"])
    if "wider_check" in rep:
        lines += _section("Wider check (a longer held-out period, for a more reliable verdict)", rep["wider_check"])
    lines += ["> Daily price = mean modal price over a market's varieties and grades. Nothing was filled or "
              "interpolated. Test-period data was never used for training or tuning.", ""]
    return "\n".join(lines)
