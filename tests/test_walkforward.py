"""Tests for app.historical.walkforward (synthetic random-walk data, real model fits)."""
import json
import os
from datetime import date

import numpy as np
import pandas as pd

from app.historical import forecast as fc
from app.historical import walkforward as wf


def synthetic(path, start=date(2024, 1, 1), end=date(2025, 9, 30), seed=1, crops=(("Wheat", 2400), ("Gram", 5400))):
    """Random-walk prices (no real signal), a statewide shock, no reports on Sundays and 10% random gaps."""
    rng = np.random.default_rng(seed)
    days = pd.date_range(start, end)
    shock = np.cumsum(rng.normal(0, 0.004, len(days)))
    rows = []
    for crop, base in crops:
        for m in range(8):
            walk = np.cumsum(rng.normal(0, 0.006, len(days)))
            price = base * np.exp(shock + walk)
            for i, d in enumerate(days):
                if d.dayofweek == 6 or rng.random() < 0.1:
                    continue
                rows.append({"date": d.strftime("%Y-%m-%d"), "district": f"D{m % 3}", "market": f"M{m}",
                             "commodity": crop, "modal_price": round(price[i], 0)})
    pd.DataFrame(rows).to_csv(path, index=False)


def mean_reverting(path, seed=11):
    """Prices with a real, learnable pattern: deviations from a long-run level decay (Ornstein-Uhlenbeck)."""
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


def _samples(tmp_path, **kw):
    p = tmp_path / "training_dataset.csv"
    synthetic(p, **kw)
    return p, fc.make_features(fc.load_daily(p), 7)


# ---------------------------------------------------------------------------------------- folds
def test_fold_starts_and_month_arithmetic():
    assert wf.add_months(date(2025, 11, 1), 2) == date(2026, 1, 1)
    assert wf.fold_starts(date(2025, 7, 15), date(2025, 9, 30)) == [date(2025, 7, 1), date(2025, 8, 1), date(2025, 9, 1)]
    assert wf.fold_starts(date(2025, 7, 1), date(2025, 12, 31), 3) == [date(2025, 7, 1), date(2025, 10, 1)]


def test_every_fold_trains_only_on_what_is_known_and_tests_are_disjoint(tmp_path):
    _, samples = _samples(tmp_path)
    starts = wf.fold_starts(date(2025, 6, 1), date(2025, 9, 30))
    seen = []
    for start, nxt, train, test in wf.make_folds(samples, starts):
        s = fc.to_day(start)
        assert len(train) > 500 and len(test) > 50
        assert train["target_day"].max() < s                    # no target on/after the month starts
        assert train["latest_target_day"].max() < s
        assert test["origin_day"].min() >= s
        if nxt is not None:
            assert test["origin_day"].max() < fc.to_day(nxt)
        seen.append(set(zip(test["commodity"], test["market"], test["origin_day"])))
    for i in range(len(seen)):
        for j in range(i + 1, len(seen)):
            assert not (seen[i] & seen[j])                      # no sample is tested twice


def test_removing_everything_from_the_month_on_changes_nothing_in_the_training_matrix(tmp_path):
    p, samples = _samples(tmp_path)
    daily = fc.load_daily(p)
    start = date(2025, 8, 1)
    full = next(wf.make_folds(samples, [start]))[2]
    trimmed_samples = fc.make_features(daily[daily["day"] < fc.to_day(start)], 7)
    trimmed = next(wf.make_folds(trimmed_samples, [start]))[2]
    key = fc.KEYS + ["origin_day"]
    a = full.sort_values(key).reset_index(drop=True)
    b = trimmed.sort_values(key).reset_index(drop=True)
    pd.testing.assert_frame_equal(a[key + fc.FEATURES + ["y"]], b[key + fc.FEATURES + ["y"]])


# ------------------------------------------------------------------------------------ statistics
def _arrays(model_scale, seed=0, weeks=20, per_day=6):
    rng = np.random.default_rng(seed)
    n = weeks * 7 * per_day
    origin = np.repeat(np.arange(20000, 20000 + weeks * 7), per_day)
    actual = 1000 + rng.normal(0, 20, n)
    e = rng.choice([-1, 1], n) * rng.uniform(5, 15, n)
    return actual, actual + model_scale * e, actual + e, origin


def test_compare_calls_better_worse_and_ties_correctly():
    a, m, naive, o = _arrays(0.5)
    r = wf.compare(a, m, naive, o)
    assert r["verdict"] == "BETTER" and 40 < r["improvement_pct"] < 60 and r["ci_low_pct"] > 0
    a, m, naive, o = _arrays(2.0)
    assert wf.compare(a, m, naive, o)["verdict"] == "WORSE"
    a, m, naive, o = _arrays(1.0)
    r = wf.compare(a, naive, naive, o)
    assert r["verdict"] == "NOT DISTINGUISHABLE" and r["improvement_pct"] == 0


def test_compare_does_not_claim_an_edge_from_noise_and_refuses_tiny_samples():
    rng = np.random.default_rng(5)
    a, _, naive, o = _arrays(1.0, weeks=20)
    noise_model = a + rng.choice([-1, 1], len(a)) * rng.uniform(5, 15, len(a))   # same error size, unrelated
    assert wf.compare(a, noise_model, naive, o)["verdict"] == "NOT DISTINGUISHABLE"
    a, m, naive, o = _arrays(0.5, weeks=3)
    assert wf.compare(a, m, naive, o)["verdict"].startswith("TOO FEW WEEKS")


def test_direction_interval_separates_skill_from_chance():
    rng = np.random.default_rng(2)
    weeks, per_day = 20, 8
    n = weeks * 7 * per_day
    o = np.repeat(np.arange(20000, 20000 + weeks * 7), per_day)
    last = np.full(n, 1000.0)
    actual = last * np.where(rng.random(n) < 0.5, 1.05, 0.95)
    right = np.where(rng.random(n) < 0.8, actual, 2000 - actual)       # 80% correct direction
    coin = np.where(rng.random(n) < 0.5, 1050.0, 950.0)
    assert wf.direction(actual, right, last, o)["verdict"] == "ABOVE CHANCE"
    assert wf.direction(actual, coin, last, o)["verdict"] == "NOT DISTINGUISHABLE FROM CHANCE"


# ------------------------------------------------------------------------------------ end to end
def test_run_walkforward_end_to_end(tmp_path):
    p, samples = _samples(tmp_path)
    log = []
    rep = wf.run_walkforward(tmp_path, date(2025, 7, 1), n_boot=300, progress=log.append)
    assert rep["n_folds"] == 3 and [f["start"] for f in rep["folds"]] == ["2025-07-01", "2025-08-01", "2025-09-01"]
    assert rep["n_forecasts"] == sum(f["n_test"] for f in rep["folds"])
    for f in rep["folds"]:                                              # each fold only knows the past
        assert f["trained_through"] < f["start"]
    for name in ("walkforward_report.md", "walkforward_report.json", "walkforward_predictions.csv"):
        assert (tmp_path / name).exists()
    pred = pd.read_csv(tmp_path / "walkforward_predictions.csv")
    assert len(pred) == rep["n_forecasts"]
    first = pred[pred["fold"] == "2025-07-01"]
    assert np.allclose(first["pred_r"], first["pred_s"])                # fold 1: retrained == the stale model
    later = pred[pred["fold"] == "2025-09-01"]
    assert not np.allclose(later["pred_r"], later["pred_s"])            # later folds really are retrained
    manual = float(np.mean(np.abs(pred["naive_pred"] - pred["actual_price"])))
    got = rep["overall"]["retrained_vs_naive"]["mae_b"]
    assert abs(manual - got) < 0.01                                      # naive MAE reproduced independently
    assert set(rep["by_commodity"]) == {"Wheat", "Gram"} and len(rep["by_month"]) == 3
    # pure random walks: a model cannot honestly beat "price stays the same"
    assert rep["overall"]["retrained_vs_naive"]["verdict"] != "BETTER"
    assert all(not v["decision"].startswith("SUPPORTED") for v in rep["by_commodity"].values())
    md = (tmp_path / "walkforward_report.md").read_text()
    assert "Retrained monthly vs" in md and "By commodity" in md and "Price range (10-90%) calibration" in md
    assert "calibration" in rep and "verdict" in rep["calibration"]
    assert json.loads((tmp_path / "walkforward_report.json").read_text())["n_folds"] == 3


def test_step_months_retrains_less_often(tmp_path):
    _samples(tmp_path)
    rep = wf.run_walkforward(tmp_path, date(2025, 7, 1), step_months=2, n_boot=100, progress=lambda *_: None)
    assert [f["start"] for f in rep["folds"]] == ["2025-07-01", "2025-09-01"]


def test_folds_without_enough_training_history_are_skipped_not_fatal(tmp_path):
    _samples(tmp_path)
    rep = wf.run_walkforward(tmp_path, date(2024, 1, 1), n_boot=100, progress=lambda *_: None,
                             last_test=date(2024, 6, 30))
    skipped = {s["start"]: s["reason"] for s in rep["skipped_folds"]}
    assert {"2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01"} <= set(skipped)
    assert "span" in skipped["2024-04-01"] or "training samples" in skipped["2024-04-01"]
    assert [f["start"] for f in rep["folds"]] == ["2024-05-01", "2024-06-01"]
    assert rep["stale_model_trained_through"] == rep["folds"][0]["trained_through"]   # stated, not hidden


def test_a_fold_whose_fit_fails_is_reported_and_skipped(tmp_path):
    _samples(tmp_path)
    real = fc.fit
    calls = {"n": 0}

    def flaky(train, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("boom")
        return real(train, *a, **k)
    fc.fit = flaky
    try:
        rep = wf.run_walkforward(tmp_path, date(2025, 7, 1), n_boot=100, progress=lambda *_: None)
    finally:
        fc.fit = real
    assert [f["start"] for f in rep["folds"]] == ["2025-07-01", "2025-09-01"]
    assert rep["skipped_folds"][0]["start"] == "2025-08-01" and "boom" in rep["skipped_folds"][0]["reason"]


def test_missing_input_and_bad_range_give_clear_errors(tmp_path):
    for bad in (lambda: wf.run_walkforward(tmp_path, date(2025, 7, 1)),):
        try:
            bad()
        except FileNotFoundError as exc:
            assert "prepare-ml" in str(exc)
        else:
            raise AssertionError("expected FileNotFoundError")
    _samples(tmp_path)
    try:
        wf.run_walkforward(tmp_path, date(2030, 1, 1))
    except ValueError as exc:
        assert "--first-test" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_cli_walkforward_runs(tmp_path):
    from scripts import forecast as cli
    p = tmp_path / "ml"
    p.mkdir()
    synthetic(p / "training_dataset.csv")
    os.environ["HIST_DATA_DIR"] = str(tmp_path)
    try:
        code = cli.main(["walkforward", "--first-test", "2025-08-01", "--boot", "100"])
    finally:
        del os.environ["HIST_DATA_DIR"]
    assert code == 0 and (p / "walkforward_report.md").exists()


def test_the_method_can_detect_real_skill_when_it_exists(tmp_path):
    """Power check: with a genuinely predictable pattern the verdict must be BETTER (otherwise a 'no edge'
    verdict on real data would mean nothing). Pure random walks are covered in the end-to-end test."""
    mean_reverting(tmp_path / "training_dataset.csv")
    rep = wf.run_walkforward(tmp_path, date(2025, 7, 1), n_boot=500, progress=lambda *_: None)
    r = rep["overall"]["retrained_vs_naive"]
    assert r["verdict"] == "BETTER" and r["ci_low_pct"] > 0 and r["improvement_pct"] > 3
    assert any(v["decision"].startswith("SUPPORTED") for v in rep["by_commodity"].values())
