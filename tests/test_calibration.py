"""Tests for app.historical.calibration and app.historical.publish (synthetic data)."""
import hashlib
import json
import os
from datetime import date, timedelta

import numpy as np
import pandas as pd

from app.historical import calibration as cal
from app.historical import forecast as fc
from app.historical import publish


# ----------------------------------------------------------------------------------- helpers
def make_pool(months=8, per_month=1500, half_width=0.02, seed=0, shift_last_month=1.0):
    """Realised forecasts with iid log-return errors (Wheat sd 3%, Gram sd 5%) and intervals that are too narrow."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(months):
        start = date(2025, 1 + i, 1)
        sd_mult = shift_last_month if i == months - 1 else 1.0
        for j in range(per_month):
            crop, sd = ("Wheat", 0.03) if j % 2 == 0 else ("Gram", 0.05)
            origin = start + timedelta(days=int(rng.integers(0, 27)))
            last = 2500.0
            y = rng.normal(0, sd * sd_mult)
            rows.append({"fold": start.isoformat(), "commodity": crop, "origin_day": fc.to_day(origin),
                         "target_day": fc.to_day(origin) + 7, "last_price": last, "target_price": last * np.exp(y),
                         "p10_r": last * np.exp(-half_width), "p90_r": last * np.exp(half_width)})
    return pd.DataFrame(rows)


def _write_report(ml, data_last="2025-09-30", horizon=7, decisions=None):
    decisions = decisions or {"Wheat": "SUPPORTED: beat 'price stays the same'",
                              "Gram": "NOT SUPPORTED: no proven edge over 'price stays the same'",
                              "Mustard": "WORSE than 'price stays the same'"}
    ml.mkdir(parents=True, exist_ok=True)
    (ml / "walkforward_report.json").write_text(json.dumps({
        "data_last_day": data_last, "horizon_days": horizon,
        "by_commodity": {c: {"decision": d} for c, d in decisions.items()}}), encoding="utf-8")


def _write_realised(ml, pool):
    d = pool.copy()
    d["target_date"] = [fc.from_day(x).isoformat() for x in d["target_day"]]
    d.rename(columns={"last_price": "naive_pred", "target_price": "actual_price"})[
        ["commodity", "naive_pred", "actual_price", "p10_r", "p90_r", "target_date"]].to_csv(
        ml / "walkforward_predictions.csv", index=False)


def _forecasts(crops=("Wheat", "Gram", "Mustard")):
    rows = []
    for c in crops:
        for k in range(3):
            rows.append({"commodity": c, "district": "D", "market": f"M{k}", "last_modal_price": 2500.0,
                         "predicted_modal_price": 2510.0, "likely_low_p10": 2450.0, "likely_high_p90": 2550.0,
                         "expected_change_pct": 0.4})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------------------------ core math
def test_conformal_quantile_uses_the_finite_sample_rank():
    sc = np.arange(1, 101, dtype=float)
    assert cal.conformal_q(sc, 0.2) == 81.0              # ceil(101 * 0.8) = 81st smallest
    assert cal.conformal_q(np.array([1.0, 2.0, 3.0]), 0.2) is None   # too few scores for an 80% guarantee
    assert cal.conformal_q(np.array([]), 0.2) is None


def test_apply_offset_widens_narrows_and_never_crosses():
    last = np.array([100.0])
    lo, hi = cal.apply_offset(last, np.array([98.0]), np.array([102.0]), np.array([0.0]))
    assert np.allclose([lo[0], hi[0]], [98, 102])
    lo, hi = cal.apply_offset(last, np.array([98.0]), np.array([102.0]), np.array([0.05]))
    assert lo[0] < 98 and hi[0] > 102
    lo, hi = cal.apply_offset(last, np.array([98.0]), np.array([102.0]), np.array([-5.0]))   # absurd shrink
    assert lo[0] <= hi[0] and lo[0] > 0


def test_calibration_fixes_coverage_on_unseen_exchangeable_data():
    pool = make_pool(months=4, per_month=2500, seed=3)
    train, test = pool[pool["fold"] < "2025-04-01"], pool[pool["fold"] == "2025-04-01"]
    known = train.rename(columns={"p10_r": "p10", "p90_r": "p90", "target_price": "actual"})
    off = cal.fit_offsets(known)
    assert off["by_commodity"]["Gram"]["q"] > off["by_commodity"]["Wheat"]["q"] > 0     # noisier crop gets more room
    q = np.array([cal.q_for(off, c) for c in test["commodity"]])
    lo, hi = cal.apply_offset(test["last_price"], test["p10_r"], test["p90_r"], q)
    a = test["target_price"].to_numpy()
    raw = float(np.mean((a >= test["p10_r"]) & (a <= test["p90_r"])) * 100)
    got = float(np.mean((a >= lo) & (a <= hi)) * 100)
    assert raw < 55 and 77 <= got <= 83
    for c in ("Wheat", "Gram"):                                                        # per crop, not just on average
        m = (test["commodity"] == c).to_numpy()
        assert 76 <= np.mean((a[m] >= lo[m]) & (a[m] <= hi[m])) * 100 <= 84


def test_outcomes_not_yet_known_cannot_influence_an_offset():
    pool = make_pool(months=3).rename(columns={"p10_r": "p10", "p90_r": "p90", "target_price": "actual"})
    asof = fc.to_day(date(2025, 3, 1))
    a = cal.fit_offsets(cal.known_before(pool, asof))
    tampered = pool.copy()
    tampered.loc[tampered["target_day"] >= asof, "actual"] *= 10          # rewrite the future
    b = cal.fit_offsets(cal.known_before(tampered, asof))
    assert a == b


# ------------------------------------------------------------------------------------- backtest
def test_backtest_reports_before_and_after_coverage_per_month_and_crop():
    r = cal.backtest(make_pool(seed=1), n_boot=200)
    assert r["folds_total"] == 8 and r["folds_calibrated"] == 7            # month 1 has no earlier outcomes
    assert r["raw_coverage_pct"] < 55 and abs(r["calibrated_coverage_pct"] - 80) <= 3
    assert r["verdict"].startswith("WELL CALIBRATED") and r["calibrated_width_pct"] > r["raw_width_pct"]
    assert set(r["by_commodity"]) == {"Wheat", "Gram"} and len(r["by_month"]) == 7
    assert all(abs(v["calibrated_coverage_pct"] - 80) <= 5 for v in r["by_commodity"].values())


def test_backtest_does_not_hide_a_market_shift():
    r = cal.backtest(make_pool(seed=1, shift_last_month=2.0), n_boot=200)   # errors double in the last month
    last = r["by_month"]["2025-08-01"]
    assert last["calibrated_coverage_pct"] < 70 and last["verdict"].startswith("RANGE TOO NARROW")
    assert r["by_month"]["2025-05-01"]["verdict"].startswith("WELL CALIBRATED")


def test_backtest_with_too_little_history_says_so():
    r = cal.backtest(make_pool(months=1, per_month=500))
    assert r["n"] == 0 and r["verdict"].startswith("NOT CALIBRATED")


# ---------------------------------------------------------------------------------------- gate
def test_gate_refuses_missing_stale_and_mismatched_reports(tmp_path):
    ml = tmp_path / "ml"
    ml.mkdir()
    for fn in (lambda: publish.load_report(ml, date(2025, 9, 30), 7),):
        try:
            fn()
        except publish.GateError as exc:
            assert "walkforward" in str(exc)
        else:
            raise AssertionError("missing report must be refused")
    _write_report(ml, data_last="2025-01-01")
    try:
        publish.load_report(ml, date(2025, 9, 30), 7)
    except publish.GateError as exc:
        assert "days behind" in str(exc)
    else:
        raise AssertionError("stale report must be refused")
    _write_report(ml, horizon=14)
    try:
        publish.load_report(ml, date(2025, 9, 30), 7)
    except publish.GateError as exc:
        assert "horizon" in str(exc)
    else:
        raise AssertionError("horizon mismatch must be refused")
    (ml / "walkforward_report.json").write_text("{not json", encoding="utf-8")
    try:
        publish.load_report(ml, date(2025, 9, 30), 7)
    except publish.GateError as exc:
        assert "unreadable" in str(exc)
    else:
        raise AssertionError("corrupt report must be refused")


def test_gate_keeps_only_supported_crops(tmp_path):
    ml = tmp_path / "ml"
    _write_report(ml)
    rep = publish.load_report(ml, date(2025, 9, 30), 7)
    assert publish.supported_commodities(rep) == {"Wheat"}


# -------------------------------------------------------------------------------------- publish
def test_finalize_gates_crops_and_adds_calibrated_ranges(tmp_path):
    ml = tmp_path / "ml"
    _write_report(ml, data_last="2025-08-31")
    _write_realised(ml, make_pool(months=8, seed=2))        # outcomes through ~Sep 2025 -> not too old for 2025-09-30
    info = {"data_last_day": "2025-09-30", "horizon_days": 7}
    out, notes = publish.finalize(ml, _forecasts(), info, supported_only=True, calibrated_ranges=True)
    assert set(out["commodity"]) == {"Wheat"} and any("Withheld" in n and "Gram" in n for n in notes)
    assert (out["range_status"] == "calibrated (80%)").all()
    assert (out["range_low_80"] < 2450).all() and (out["range_high_80"] > 2550).all()   # raw range was too narrow
    assert (out["range_low_80"] < out["range_high_80"]).all()


def test_finalize_blanks_ranges_when_evidence_is_missing_or_old(tmp_path):
    ml = tmp_path / "ml"
    _write_report(ml, data_last="2025-09-30")
    info = {"data_last_day": "2025-09-30", "horizon_days": 7}
    out, notes = publish.finalize(ml, _forecasts(), info, supported_only=True, calibrated_ranges=True)
    assert out["range_low_80"].isna().all() and "missing" in out["range_status"].iloc[0]      # no predictions file
    _write_realised(ml, make_pool(months=2, seed=2))                                          # evidence ends ~Feb 2025
    out, notes = publish.finalize(ml, _forecasts(), info, supported_only=True, calibrated_ranges=True)
    assert out["range_low_80"].isna().all() and "too old" in out["range_status"].iloc[0]
    assert "re-run" in notes[-1]


def test_finalize_without_flags_changes_nothing(tmp_path):
    f = _forecasts()
    out, notes = publish.finalize(tmp_path, f, {"data_last_day": "2025-09-30", "horizon_days": 7},
                                  supported_only=False, calibrated_ranges=False)
    pd.testing.assert_frame_equal(out, f)
    assert notes == []


# -------------------------------------------------------------------------------- command line
def _mean_reverting(path, seed=11):
    rng = np.random.default_rng(seed)
    days = pd.date_range("2024-01-01", "2025-09-30")
    shock = np.cumsum(rng.normal(0, 0.004, len(days)))
    rows = []
    for crop, base in (("Wheat", 2400), ("Gram", 5400), ("Maize", 2000)):
        for m in range(10):
            x = np.zeros(len(days))
            for i in range(1, len(days)):
                x[i] = 0.93 * x[i - 1] + rng.normal(0, 0.012)
            price = base * np.exp(0.3 * shock + x)
            for i, d in enumerate(days):
                if d.dayofweek == 6 or rng.random() < 0.1:
                    continue
                rows.append({"date": d.strftime("%Y-%m-%d"), "district": f"D{m % 3}", "market": f"M{m}",
                             "commodity": crop, "modal_price": round(price[i], 0)})
    pd.DataFrame(rows).to_csv(path, index=False)


def test_cli_predict_publish_end_to_end(tmp_path):
    from scripts import forecast as cli
    ml = tmp_path / "ml"
    ml.mkdir()
    _mean_reverting(ml / "training_dataset.csv")
    os.environ["HIST_DATA_DIR"] = str(tmp_path)
    try:
        assert cli.main(["predict", "--publish"]) != 0                          # no model yet: a clean failure, not a crash
        assert not (ml / "forecasts_publish.csv").exists()
        assert cli.main(["walkforward", "--first-test", "2025-07-01", "--boot", "100"]) == 0
        assert cli.main(["train-final"]) == 0
        assert cli.main(["predict"]) == 0                                       # plain predict: unchanged behaviour
        internal = pd.read_csv(ml / "forecasts_latest.csv")
        assert set(internal["commodity"]) == {"Wheat", "Gram", "Maize"}
        assert "range_low_80" not in internal.columns and not (ml / "forecasts_publish.csv").exists()
        rep = json.loads((ml / "walkforward_report.json").read_text())
        supported = {c for c, v in rep["by_commodity"].items() if v["decision"].startswith("SUPPORTED")}
        assert supported, "the learnable synthetic data should have at least one supported crop"
        code = cli.main(["predict", "--publish", "--as-of", "2025-10-01"])
        assert code == 0
        pub = pd.read_csv(ml / "forecasts_publish.csv")
        assert set(pub["commodity"]) == supported
        assert {"range_low_80", "range_high_80", "range_status"} <= set(pub.columns)
        assert (pub["range_status"] == "calibrated (80%)").all()                # enough evidence in this run
        assert pub["range_low_80"].notna().all() and (pub["range_low_80"] < pub["range_high_80"]).all()
        assert (pub["range_low_80"] <= pub["predicted_modal_price"]).all()
        assert (pub["range_high_80"] >= pub["predicted_modal_price"]).all()
        assert len(pd.read_csv(ml / "forecasts_latest.csv")) == len(internal)   # internal file keeps every crop
        # nothing proven -> nothing published, clear exit code
        rep["by_commodity"] = {c: {"decision": "NOT SUPPORTED: no proven edge"} for c in rep["by_commodity"]}
        (ml / "walkforward_report.json").write_text(json.dumps(rep))
        (ml / "forecasts_publish.csv").unlink()
        assert cli.main(["predict", "--publish", "--as-of", "2025-10-01"]) == 1 and not (ml / "forecasts_publish.csv").exists()
        # report removed -> refused
        (ml / "walkforward_report.json").unlink()
        assert cli.main(["predict", "--supported-only"]) == 2
    finally:
        del os.environ["HIST_DATA_DIR"]
