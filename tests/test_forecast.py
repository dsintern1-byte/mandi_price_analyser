from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.historical import forecast as fc


def synthetic(path, start=date(2024, 1, 1), end=date(2025, 3, 31), seed=1):
    """Random-walk prices with a yearly cycle, a shared statewide shock and no reports on Sundays."""
    rng = np.random.default_rng(seed)
    days = pd.date_range(start, end)
    shock = np.cumsum(rng.normal(0, 0.004, len(days)))
    rows = []
    for crop, base in (("Wheat", 2400), ("Gram", 5400)):
        for m in range(8):
            walk = np.cumsum(rng.normal(0, 0.006, len(days)))
            price = base * np.exp(0.05 * np.sin(2 * np.pi * np.arange(len(days)) / 365) + shock + walk)
            for i, d in enumerate(days):
                if d.dayofweek == 6 or rng.random() < 0.1:
                    continue
                rows.append({"date": d.strftime("%Y-%m-%d"), "district": f"D{m % 3}", "market": f"M{m}",
                             "commodity": crop, "modal_price": round(price[i], 0)})
    pd.DataFrame(rows).to_csv(path, index=False)


@pytest.fixture(scope="module")
def daily(tmp_path_factory):
    p = tmp_path_factory.mktemp("fc") / "training_dataset.csv"
    synthetic(p)
    return p, fc.load_daily(p)


def test_training_never_uses_targets_on_or_after_the_test_date(daily):
    _, d = daily
    samples = fc.make_features(d, 7)
    train, test = fc.split_by_target(samples, date(2025, 3, 1))
    assert len(train) > 500 and len(test) > 50
    assert train["target_day"].max() < fc.to_day(date(2025, 3, 1))
    assert test["target_day"].min() >= fc.to_day(date(2025, 3, 1))


def test_removing_the_test_period_changes_nothing_in_the_training_matrix(daily):
    """Strongest leakage check: delete every report from the test period; the training set is identical."""
    _, d = daily
    cut = date(2025, 3, 1)
    full = fc.split_by_target(fc.make_features(d, 7), cut)[0]
    trimmed = fc.split_by_target(fc.make_features(d[d["day"] < fc.to_day(cut)], 7), cut)[0]
    key = fc.KEYS + ["origin_day"]
    a = full.sort_values(key).reset_index(drop=True)
    b = trimmed.sort_values(key).reset_index(drop=True)
    pd.testing.assert_frame_equal(a[key + fc.FEATURES + ["y"]], b[key + fc.FEATURES + ["y"]])


def test_features_ignore_future_prices(daily):
    _, d = daily
    origin = fc.to_day(date(2025, 1, 15))
    before = fc.make_features(d, 7)
    altered = d.copy()
    altered.loc[altered["day"] > origin, "price"] *= 3.0
    after = fc.make_features(altered, 7)
    key = fc.KEYS + ["origin_day"]
    x = before[before["origin_day"] <= origin].sort_values(key).reset_index(drop=True)
    y = after[after["origin_day"] <= origin].sort_values(key).reset_index(drop=True)
    pd.testing.assert_frame_equal(x[key + fc.NUM_FEATURES], y[key + fc.NUM_FEATURES])


def test_backtest_report_runs_and_is_honest_about_small_tests(daily, tmp_path):
    src, _ = daily
    (tmp_path / "training_dataset.csv").write_bytes(src.read_bytes())
    rep = fc.run_backtest(tmp_path, date(2025, 3, 30), date(2025, 3, 1), horizon=7)
    main = rep["main"]
    assert main["n_test"] < fc.MIN_TEST_ROWS and main["verdict"].startswith("TOO SMALL")
    wide = rep["wider_check"]
    assert wide["model"]["mae"] > 0 and wide["naive_last_price"]["mae"] > 0
    assert 0 <= wide["interval_coverage_pct"] <= 100
    assert (tmp_path / "forecast_report.md").exists() and (tmp_path / "backtest_predictions_2025-03-01.csv").exists()


def test_final_model_and_latest_forecast(daily, tmp_path):
    src, _ = daily
    (tmp_path / "training_dataset.csv").write_bytes(src.read_bytes())
    fc.train_final(tmp_path, 7)
    out, info = fc.forecast_latest(tmp_path, max_age_days=30)
    assert len(out) > 0 and info["series_forecast"] == len(out)
    assert (out["likely_low_p10"] <= out["predicted_modal_price"]).all()
    assert (out["predicted_modal_price"] <= out["likely_high_p90"]).all()
    assert (tmp_path / "forecasts_latest.csv").exists()


def test_missing_input_gives_a_clear_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        fc.run_backtest(tmp_path, date(2026, 12, 1), None)


def test_train_before_deletes_old_model_and_evaluate_uses_only_unseen_data(daily, tmp_path):
    src, _ = daily
    (tmp_path / "training_dataset.csv").write_bytes(src.read_bytes())
    p = fc.train_final(tmp_path, 7)                      # all-data model first
    with pytest.raises(ValueError):                      # an all-data model can never be tested honestly
        fc.evaluate_saved(tmp_path, date(2025, 2, 1))
    before = date(2025, 2, 1)
    p2 = fc.train_final(tmp_path, 7, before=before)
    assert p2 == p and p.exists()
    import joblib
    b = joblib.load(p)
    assert b["trained_before"] == "2025-02-01" and date.fromisoformat(b["trained_through"]) < before
    rep = fc.evaluate_saved(tmp_path)
    assert rep["main"]["test_from"] == "2025-02-01" and rep["main"]["n_test"] > 100
    assert set(rep["main"]["per_month"]) == {"2025-02", "2025-03", "2025-04"} or len(rep["main"]["per_month"]) >= 2
    with pytest.raises(ValueError):                      # cannot test on data the model trained on
        fc.evaluate_saved(tmp_path, date(2025, 1, 1))


def test_msp_and_district_features(daily):
    _, d = daily
    s = fc.make_features(d, 7)
    w = s[(s["commodity"] == "Wheat") & (s["origin_day"] == fc.to_day(date(2024, 6, 3)))]
    assert len(w) > 0
    assert np.allclose(w["msp_gap"], np.log(w["last_price"] / 2275))        # RMS 2024-25 wheat MSP
    assert s["rel_dist7"].notna().all() and s["dist_mom"].notna().all()
    assert set(fc.EXTRA_NUM) <= set(fc.NUM_FEATURES) and set(fc.BASE_NUM) <= set(fc.NUM_FEATURES)


def test_models_saved_without_the_new_features_still_predict(daily):
    _, d = daily
    s = fc.make_features(d, 7)
    train, test = fc.split_by_target(s, date(2025, 3, 1))
    old = fc.fit(train, num_features=fc.BASE_NUM)
    old.pop("num_features")                      # what a model saved before this change looks like
    out = fc.predict_frame(old, test)
    assert out["predicted_price"].notna().all()
