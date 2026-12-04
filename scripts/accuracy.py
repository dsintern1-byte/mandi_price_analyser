"""Exact accuracy of the retrained model from the walk-forward run (ml/walkforward_predictions.csv).
Usage: python -m scripts.accuracy        (run `python -m scripts.forecast walkforward` first)"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

from app.historical.settings import load_settings


def table(d: pd.DataFrame) -> dict:
    a, m, n = d["actual_price"], d["pred_r"], d["naive_pred"]
    em, en = (m - a).abs() / a, (n - a).abs() / a
    moved = (a / n - 1).abs() >= 0.01
    right = np.sign(m - n) == np.sign(a - n)
    return {"forecasts": len(d), "MAE model": (m - a).abs().mean(), "MAE naive": (n - a).abs().mean(),
            "MAPE model %": em.mean() * 100, "MAPE naive %": en.mean() * 100,
            "within 5% model %": (em <= .05).mean() * 100, "within 5% naive %": (en <= .05).mean() * 100,
            "within 10% model %": (em <= .10).mean() * 100, "within 10% naive %": (en <= .10).mean() * 100,
            "direction right %": right[moved].mean() * 100 if moved.any() else np.nan}


def main() -> int:
    path = load_settings().ml_dir / "walkforward_predictions.csv"
    if not path.exists():
        print(f"{path} not found: run `python -m scripts.forecast walkforward` first")
        return 2
    d = pd.read_csv(path).dropna(subset=["actual_price", "pred_r", "naive_pred"])
    d = d[d["actual_price"] > 0]
    rows = {c: table(g) for c, g in d.groupby("commodity")}
    rows["ALL CROPS"] = table(d)
    out = pd.DataFrame(rows).T
    out["forecasts"] = out["forecasts"].astype(int)
    print(f"Walk-forward forecasts {d['target_date'].min()} to {d['target_date'].max()}\n")
    print(out.round(1).to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
