"""How much of the week-to-week 'price change' is just a change in WHICH varieties/grades a market reported?
Compares the average absolute 7-day change of (a) the market's mean price over all its varieties/grades (what the
model forecasts today) with (b) like-for-like series (same market + variety + grade).  Usage: python -m scripts.noise_check"""
from __future__ import annotations

import sys

import pandas as pd

from app.historical.settings import load_settings


def weekly_abs_change(d: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    s = d.groupby(keys + ["date"], as_index=False)["price"].mean()
    nxt = s[keys + ["date", "price"]].rename(columns={"date": "next", "price": "price_next"})
    s["next"] = s["date"] + pd.Timedelta(days=7)
    m = s.merge(nxt, on=keys + ["next"])
    m["chg"] = (m["price_next"] / m["price"] - 1).abs() * 100
    return m


def main() -> int:
    path = load_settings().ml_dir / "training_dataset.csv"
    if not path.exists():
        print(f"{path} not found: run `python -m scripts.historical_data prepare-ml` first")
        return 2
    d = pd.read_csv(path, usecols=["date", "district", "market", "commodity", "variety", "grade", "modal_price"])
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d["price"] = pd.to_numeric(d["modal_price"], errors="coerce")
    d = d.dropna(subset=["date", "price"])
    d = d[d["price"] > 0]
    rows = {}
    for c, g in d.groupby("commodity"):
        a = weekly_abs_change(g, ["district", "market"])
        b = weekly_abs_change(g, ["district", "market", "variety", "grade"])
        rows[c] = {"market-mean pairs": len(a), "avg |7-day change| % (market mean)": a["chg"].mean(),
                   "like-for-like pairs": len(b), "avg |7-day change| % (like-for-like)": b["chg"].mean()}
    out = pd.DataFrame(rows).T
    out["noise removed %"] = (1 - out.iloc[:, 3] / out.iloc[:, 1]) * 100
    print(out.round(2).to_string())
    print("\nA large 'noise removed %' means much of the week-to-week movement is a change in which varieties were "
          "reported, not a real price change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())