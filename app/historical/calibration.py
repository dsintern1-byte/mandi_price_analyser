"""Calibrate the 10-90% price range with split-conformal adjustment, then test it honestly.

Problem: the model's own 10-90% range contained the real price only ~67% of the time (should be ~80%).

Fix (conformalized quantile regression, Romano et al. 2019), done in log-return space:
    score_i = max(log(p10_i/last_i) - y_i,  y_i - log(p90_i/last_i))      y_i = log(actual_i/last_i)
    Q       = the ceil((n+1)*0.8)/n quantile of the scores
    calibrated range = [ log p10 - Q , log p90 + Q ]      (Q > 0 widens the range, Q < 0 narrows it)

The scores come from REALISED OUT-OF-SAMPLE forecasts of the walk-forward backtest (forecasts whose models
had never seen the outcome), restricted to outcomes already known on the day of use and to a recent window,
and are computed per commodity (a crop with too few scores falls back to the all-crop value).

Honesty about the guarantee: conformal coverage assumes the future resembles the calibration window. Markets
shift, so coverage is MEASURED, not assumed: `backtest` calibrates every month using only outcomes known before
that month and reports the coverage actually achieved, by month and by crop.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

ALPHA = 0.2              # 80% range
WINDOW_DAYS = 183        # use roughly the last six months of realised outcomes
MIN_GROUP = 300          # scores needed to trust a per-commodity offset
MIN_GLOBAL = 1000        # scores needed to calibrate at all
TOLERANCE_PTS = 3.0      # "well calibrated" = within 3 percentage points of the 80% target
N_BOOT = 1000


# ------------------------------------------------------------------------------------------ core
def scores(last, p10, p90, actual) -> np.ndarray:
    last, p10, p90, actual = (np.asarray(x, dtype=float) for x in (last, p10, p90, actual))
    lo, hi, y = np.log(p10 / last), np.log(p90 / last), np.log(actual / last)
    return np.maximum(lo - y, y - hi)


def conformal_q(sc: np.ndarray, alpha: float = ALPHA) -> float | None:
    """Finite-sample split-conformal quantile. None when there are too few scores for the requested level."""
    n = len(sc)
    k = math.ceil((n + 1) * (1 - alpha))
    if n == 0 or k > n:
        return None
    return float(np.sort(sc)[k - 1])


def apply_offset(last, p10, p90, q):
    """Widen/narrow the range by q in log space. Never lets the low and high ends cross."""
    last, p10, p90, q = (np.asarray(x, dtype=float) for x in (last, p10, p90, q))
    lo, hi = np.log(p10 / last), np.log(p90 / last)
    mid = (lo + hi) / 2
    lo2, hi2 = np.minimum(lo - q, mid), np.maximum(hi + q, mid)
    return last * np.exp(lo2), last * np.exp(hi2)


def fit_offsets(known: pd.DataFrame, alpha: float = ALPHA, min_group: int = MIN_GROUP,
                min_global: int = MIN_GLOBAL) -> dict:
    """known: realised forecasts with columns commodity, last_price, p10, p90, actual."""
    sc = scores(known["last_price"], known["p10"], known["p90"], known["actual"]) if len(known) else np.array([])
    glob = conformal_q(sc, alpha) if len(sc) >= min_global else None
    out = {"global": {"q": glob, "n": int(len(sc))}, "by_commodity": {}}
    if len(known):
        for c, idx in known.groupby("commodity").indices.items():
            q = conformal_q(sc[idx], alpha) if len(idx) >= min_group else None
            out["by_commodity"][c] = ({"q": q, "n": int(len(idx)), "source": "own"} if q is not None else
                                      {"q": glob, "n": int(len(idx)), "source": "global" if glob is not None else None})
    return out


def q_for(offsets: dict, commodity: str) -> float | None:
    e = offsets["by_commodity"].get(commodity)
    return e["q"] if e is not None else offsets["global"]["q"]


def known_before(pool: pd.DataFrame, asof_day: int, window_days: int = WINDOW_DAYS) -> pd.DataFrame:
    """Realised forecasts whose outcome was known before `asof_day` and falls in the recent window."""
    m = (pool["target_day"] < asof_day) & (pool["target_day"] >= asof_day - window_days)
    return pool.loc[m, ["commodity", "last_price", "p10", "p90", "actual"]]


# -------------------------------------------------------------------------------------- backtest
def backtest(pool: pd.DataFrame, alpha: float = ALPHA, window_days: int = WINDOW_DAYS, min_group: int = MIN_GROUP,
             min_global: int = MIN_GLOBAL, n_boot: int = N_BOOT) -> dict:
    """pool columns: fold (YYYY-MM-DD month start), commodity, origin_day, target_day, last_price, target_price,
    p10_r, p90_r. Each month is calibrated using only outcomes known before it started."""
    from .forecast import to_day
    from .walkforward import _block_ratio

    p = pool.rename(columns={"p10_r": "p10", "p90_r": "p90", "target_price": "actual"})
    rows = []
    for fold, g in p.groupby("fold", sort=True):
        asof = to_day(pd.Timestamp(fold).date())
        off = fit_offsets(known_before(p, asof, window_days), alpha, min_group, min_global)
        q = np.array([q_for(off, c) if q_for(off, c) is not None else np.nan for c in g["commodity"]], dtype=float)
        ok = ~np.isnan(q)
        if not ok.any():
            continue
        gg = g[ok]
        lo, hi = apply_offset(gg["last_price"], gg["p10"], gg["p90"], q[ok])
        a, last = gg["actual"].to_numpy(float), gg["last_price"].to_numpy(float)
        rows.append(pd.DataFrame({
            "fold": fold, "commodity": gg["commodity"].to_numpy(), "origin_day": gg["origin_day"].to_numpy(),
            "raw_hit": ((a >= gg["p10"]) & (a <= gg["p90"])).to_numpy(), "cal_hit": (a >= lo) & (a <= hi),
            "raw_w": ((gg["p90"] - gg["p10"]) / last).to_numpy(), "cal_w": (hi - lo) / last}))
    base = {"target_pct": (1 - alpha) * 100, "window_days": window_days, "tolerance_pts": TOLERANCE_PTS}
    if not rows:
        return {**base, "n": 0, "verdict": "NOT CALIBRATED: no month had enough earlier outcomes to calibrate from"}
    r = pd.concat(rows, ignore_index=True)
    rng = np.random.default_rng(0)
    blocks = r["origin_day"].to_numpy(np.int64) // 7

    def cov(mask):
        h = r.loc[mask, "cal_hit"].to_numpy(float)
        point, lo, hi, _ = _block_ratio(blocks[mask], h, np.ones_like(h), rng, n_boot)
        return point * 100, (None if lo is None else lo * 100), (None if hi is None else hi * 100)

    def summary(mask):
        sub = r[mask]
        c, lo, hi = cov(mask)
        return {"n": int(len(sub)), "raw_coverage_pct": float(sub["raw_hit"].mean() * 100), "calibrated_coverage_pct": c,
                "ci_low_pct": lo, "ci_high_pct": hi, "raw_width_pct": float(sub["raw_w"].mean() * 100),
                "calibrated_width_pct": float(sub["cal_w"].mean() * 100), "verdict": _verdict(c, alpha)}

    out = {**base, **summary(np.ones(len(r), bool)), "folds_calibrated": int(r["fold"].nunique()),
           "folds_total": int(p["fold"].nunique())}
    out["by_commodity"] = {c: summary((r["commodity"] == c).to_numpy()) for c in sorted(r["commodity"].unique())}
    out["by_month"] = {m: summary((r["fold"] == m).to_numpy()) for m in sorted(r["fold"].unique())}
    return out


def _verdict(cov_pct: float, alpha: float) -> str:
    target = (1 - alpha) * 100
    if abs(cov_pct - target) <= TOLERANCE_PTS:
        return f"WELL CALIBRATED (within {TOLERANCE_PTS:.0f} points of {target:.0f}%)"
    return ("RANGE TOO NARROW (under-covers)" if cov_pct < target else "RANGE TOO WIDE (over-covers)")
