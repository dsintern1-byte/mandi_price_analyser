"""Turn the internal forecasts into a publishable file: proven crops only, with calibrated price ranges.

Both steps depend on the last `walkforward` run (ml/walkforward_report.json and walkforward_predictions.csv):

  * Gate: only commodities the walk-forward test marked SUPPORTED are kept. If the report is missing, stale
    or for a different horizon, publishing is refused rather than guessed.
  * Ranges: a split-conformal offset per commodity, computed from the realised out-of-sample forecasts of the
    last ~6 months, widens or narrows each forecast's 10-90% range to the 80% it is meant to be (see
    calibration.py). If there is not enough recent evidence, the range is left blank and says why.

The internal file (forecasts_latest.csv) is never changed; the publishable one is forecasts_publish.csv.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from . import calibration as cal
from .forecast import to_day

MAX_REPORT_AGE_DAYS = 45      # the walk-forward results may lag the data by at most this many days


class GateError(Exception):
    """Publishing was refused; the message says what to run next."""


def load_report(ml_dir: Path, data_last_day: date, horizon: int, max_age_days: int = MAX_REPORT_AGE_DAYS) -> dict:
    path = ml_dir / "walkforward_report.json"
    if not path.exists():
        raise GateError(f"{path.name} not found: run `python -m scripts.forecast walkforward` first, "
                        "so the crops can be checked against 'price stays the same'.")
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
        last = date.fromisoformat(rep["data_last_day"])
        rep["by_commodity"], rep["horizon_days"]  # noqa: B018  (presence check)
    except (ValueError, KeyError, TypeError) as exc:
        raise GateError(f"{path.name} is unreadable ({exc}); re-run `python -m scripts.forecast walkforward`.") from exc
    if int(rep["horizon_days"]) != int(horizon):
        raise GateError(f"the walk-forward report is for a {rep['horizon_days']}-day horizon but the model forecasts "
                        f"{horizon} days; re-run `python -m scripts.forecast walkforward`.")
    age = (data_last_day - last).days
    if age > max_age_days:
        raise GateError(f"the walk-forward report is {age} days behind the data (it ends {last}, the data ends "
                        f"{data_last_day}); re-run `python -m scripts.forecast walkforward`.")
    return rep


def supported_commodities(rep: dict) -> set[str]:
    return {c for c, v in rep["by_commodity"].items() if str(v.get("decision", "")).startswith("SUPPORTED")}


def load_realised(ml_dir: Path) -> pd.DataFrame | None:
    """Realised out-of-sample forecasts from the walk-forward run, shaped for calibration."""
    path = ml_dir / "walkforward_predictions.csv"
    if not path.exists():
        return None
    d = pd.read_csv(path, usecols=["commodity", "naive_pred", "actual_price", "p10_r", "p90_r", "target_date"])
    d["target_day"] = (pd.to_datetime(d["target_date"]).values.astype("datetime64[D]").astype(np.int64))
    d = d.rename(columns={"naive_pred": "last_price", "actual_price": "actual", "p10_r": "p10", "p90_r": "p90"})
    d = d[(d["last_price"] > 0) & (d["p10"] > 0) & (d["p90"] > 0) & (d["actual"] > 0)]
    return d


def add_calibrated_ranges(out: pd.DataFrame, ml_dir: Path, data_last_day: date, window_days: int = cal.WINDOW_DAYS,
                          max_age_days: int = MAX_REPORT_AGE_DAYS) -> tuple[pd.DataFrame, str, dict | None]:
    """Add range_low_80 / range_high_80 / range_status. Returns (frame, one-line note, offsets used)."""
    out = out.copy()
    out["range_low_80"], out["range_high_80"] = np.nan, np.nan
    realised = load_realised(ml_dir)
    if realised is None:
        out["range_status"] = "no range: walkforward_predictions.csv missing (run `walkforward`)"
        return out, "No calibrated ranges: run `python -m scripts.forecast walkforward` first.", None
    newest = date.fromordinal(date(1970, 1, 1).toordinal() + int(realised["target_day"].max()))
    if (data_last_day - newest).days > max_age_days:
        out["range_status"] = f"no range: calibration evidence ends {newest}, too old"
        return out, f"No calibrated ranges: the walk-forward evidence ends {newest}; re-run `walkforward`.", None
    asof = to_day(data_last_day) + 1                        # every outcome up to the data end is known
    off = cal.fit_offsets(cal.known_before(realised, asof, window_days))
    q = np.array([(cal.q_for(off, c) if cal.q_for(off, c) is not None else np.nan) for c in out["commodity"]], dtype=float)
    ok = ~np.isnan(q)
    if ok.any():
        lo, hi = cal.apply_offset(out.loc[ok, "last_modal_price"], out.loc[ok, "likely_low_p10"],
                                  out.loc[ok, "likely_high_p90"], q[ok])
        out.loc[ok, "range_low_80"], out.loc[ok, "range_high_80"] = np.round(lo), np.round(hi)
    out["range_status"] = np.where(ok, "calibrated (80%)", "no range: too little recent evidence")
    n = off["global"]["n"]
    return out, f"Calibrated 80% ranges from {n:,} realised forecasts of the last {window_days} days.", off


def finalize(ml_dir: Path, out: pd.DataFrame, info: dict, *, supported_only: bool, calibrated_ranges: bool,
             max_report_age_days: int = MAX_REPORT_AGE_DAYS) -> tuple[pd.DataFrame, list[str]]:
    """Apply the requested publishing steps. Raises GateError if the evidence they rely on is missing or stale."""
    notes: list[str] = []
    data_last = date.fromisoformat(info["data_last_day"])
    if supported_only:
        rep = load_report(ml_dir, data_last, info["horizon_days"], max_report_age_days)
        keep = supported_commodities(rep)
        dropped = sorted(set(out["commodity"]) - keep)
        out = out[out["commodity"].isin(keep)].reset_index(drop=True)
        notes.append("Published crops (proven better than 'price stays the same' in the walk-forward test): "
                     + (", ".join(sorted(keep)) or "none"))
        if dropped:
            notes.append("Withheld (no proven edge): " + ", ".join(dropped))
    if calibrated_ranges:
        out, note, _ = add_calibrated_ranges(out, ml_dir, data_last, max_age_days=max_report_age_days)
        notes.append(note)
    return out, notes


def apply_publish_filters(out: pd.DataFrame, today: date, min_days_ahead: int | None = 1,
                          max_change_pct: float | None = 10.0) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    """Split forecasts into (kept, withheld, notes).

    * date filter: forecast_for_date must be at least `min_days_ahead` days after `today` (default: tomorrow or
      later), so a forecast for a day that has already passed is never published. None switches it off.
    * size filter: |expected_change_pct| above `max_change_pct` (default 10) is withheld, because moves that big
      come from thin or erratic markets. None or 0 switches it off.
    Withheld rows keep every column and gain `withheld_reason`; nothing is silently dropped.
    """
    why = pd.Series([[] for _ in range(len(out))], index=out.index, dtype=object)
    n_date = n_big = 0
    if min_days_ahead is not None and len(out):
        earliest = pd.Timestamp(today) + pd.Timedelta(days=min_days_ahead)
        past = (pd.to_datetime(out["forecast_for_date"]) < earliest).to_numpy()
        n_date = int(past.sum())
        for i in np.flatnonzero(past):
            why.iloc[i] = why.iloc[i] + [f"forecast date already passed or too soon (needs {earliest.date()} or later)"]
    if max_change_pct and len(out):
        big = (out["expected_change_pct"].abs() > max_change_pct).to_numpy()
        n_big = int(big.sum())
        for i in np.flatnonzero(big):
            why.iloc[i] = why.iloc[i] + [f"expected change beyond +/-{max_change_pct:g}%"]
    held = why.map(bool)
    withheld = out[held].copy()
    withheld["withheld_reason"] = why[held].map("; ".join)
    kept = out[~held].reset_index(drop=True)
    notes = []
    if n_date:
        notes.append(f"Withheld {n_date} forecast(s) whose date has already passed (collect fresher data to avoid this).")
    if n_big:
        notes.append(f"Withheld {n_big} forecast(s) with an expected change beyond +/-{max_change_pct:g}% (usually thin markets).")
    return kept, withheld.reset_index(drop=True), notes
