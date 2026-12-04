"""Would scaling the model's predicted change toward zero lower the error? Tested out of sample, no retraining.

For each crop and each walk-forward month, the scale factor a (0 = 'price stays the same', 1 = the model as is) is
chosen using ONLY forecasts whose outcome was already known before that month began, then applied to that month.
Needs ml/walkforward_predictions.csv.   Usage: python -m scripts.shrink_check"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

from app.historical.settings import load_settings

GRID = (0.0, 0.25, 0.5, 0.75, 1.0)
MIN_HISTORY = 300


def run(d: pd.DataFrame) -> pd.DataFrame:
    d = d.dropna(subset=["actual_price", "pred_r", "naive_pred", "fold", "target_date"]).copy()
    d["fold"], d["target_date"] = pd.to_datetime(d["fold"]), pd.to_datetime(d["target_date"])
    d["shrunk"], d["alpha"] = d["pred_r"], 1.0
    for c, g in d.groupby("commodity"):
        for fold, cur in g.groupby("fold"):
            hist = g[g["target_date"] < fold]
            if len(hist) < MIN_HISTORY:
                continue
            maes = [np.mean(np.abs(hist["naive_pred"] + a * (hist["pred_r"] - hist["naive_pred"]) - hist["actual_price"]))
                    for a in GRID]
            a = GRID[int(np.argmin(maes))]
            d.loc[cur.index, "alpha"] = a
            d.loc[cur.index, "shrunk"] = cur["naive_pred"] + a * (cur["pred_r"] - cur["naive_pred"])
    return d


def main() -> int:
    path = load_settings().ml_dir / "walkforward_predictions.csv"
    if not path.exists():
        print(f"{path} not found: run `python -m scripts.forecast walkforward` first")
        return 2
    d = run(pd.read_csv(path))
    rows = {}
    for c, g in list(d.groupby("commodity")) + [("ALL CROPS", d)]:
        a = g["actual_price"]
        mae = lambda p: float(np.mean(np.abs(p - a)))  # noqa: E731
        rows[c] = {"forecasts": len(g), "MAE naive": mae(g["naive_pred"]), "MAE model": mae(g["pred_r"]),
                   "MAE shrunk": mae(g["shrunk"]), "avg scale used": g["alpha"].mean()}
    out = pd.DataFrame(rows).T
    out["forecasts"] = out["forecasts"].astype(int)
    out["shrunk vs model %"] = (1 - out["MAE shrunk"] / out["MAE model"]) * 100
    out["shrunk vs naive %"] = (1 - out["MAE shrunk"] / out["MAE naive"]) * 100
    print(out.round(2).to_string())
    print("\nPositive % = lower error. 'avg scale used' near 1 means the model needs no shrinking; near 0 means it "
          "adds little beyond 'price stays the same'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())