"""Tests for the publish-time filters: past-dated forecasts and extreme moves are withheld, with reasons."""
import json
import os
from datetime import date

import pandas as pd

from app.historical import publish

TODAY = date(2026, 12, 4)


def frame(rows):
    return pd.DataFrame(rows, columns=["commodity", "market", "forecast_for_date", "expected_change_pct"])


def test_past_and_extreme_forecasts_are_withheld_with_reasons():
    f = frame([("Bajra", "A", "2026-12-02", 1.0),      # date already passed
               ("Bajra", "B", "2026-12-03", 0.5),      # yesterday: passed
               ("Bajra", "C", "2026-12-04", 0.5),      # today: too soon for the default (tomorrow or later)
               ("Bajra", "D", "2026-12-05", 0.5),      # tomorrow: kept
               ("Maize", "E", "2026-12-09", 14.4),     # too big
               ("Maize", "F", "2026-12-09", -12.1),    # too big (negative)
               ("Maize", "G", "2026-12-09", 10.0),     # exactly at the limit: kept
               ("Maize", "H", "2026-12-01", 15.0)])    # both reasons
    kept, held, notes = publish.apply_publish_filters(f, TODAY)
    assert list(kept["market"]) == ["D", "G"]
    assert set(held["market"]) == {"A", "B", "C", "E", "F", "H"}
    reasons = dict(zip(held["market"], held["withheld_reason"]))
    assert "already passed" in reasons["A"] and "beyond" in reasons["E"]
    assert "already passed" in reasons["H"] and "beyond" in reasons["H"] and ";" in reasons["H"]
    assert len(notes) == 2 and "4" in notes[0] and "3" in notes[1]
    assert len(kept) + len(held) == len(f)                   # nothing silently dropped


def test_filters_can_be_switched_off_and_empty_input_is_safe():
    f = frame([("Bajra", "A", "2026-12-02", 40.0)])
    kept, held, notes = publish.apply_publish_filters(f, TODAY, min_days_ahead=None, max_change_pct=None)
    assert len(kept) == 1 and held.empty and notes == []
    kept, held, notes = publish.apply_publish_filters(f, TODAY, min_days_ahead=None, max_change_pct=0)
    assert len(kept) == 1
    kept, held, notes = publish.apply_publish_filters(f.iloc[0:0], TODAY)
    assert kept.empty and held.empty and notes == []


def test_min_days_ahead_is_adjustable():
    f = frame([("Bajra", "A", "2026-12-06", 1.0)])
    assert len(publish.apply_publish_filters(f, TODAY, min_days_ahead=2)[0]) == 1
    assert len(publish.apply_publish_filters(f, TODAY, min_days_ahead=3)[0]) == 0


def test_cli_writes_withheld_file_and_removes_it_when_nothing_is_withheld(tmp_path):
    from scripts import forecast as cli
    from tests.test_calibration import _mean_reverting
    ml = tmp_path / "ml"
    ml.mkdir()
    _mean_reverting(ml / "training_dataset.csv")
    os.environ["HIST_DATA_DIR"] = str(tmp_path)
    try:
        assert cli.main(["walkforward", "--first-test", "2025-07-01", "--boot", "100"]) == 0
        assert cli.main(["train-final"]) == 0
        # today = far in the future: every forecast date has passed -> nothing published, reasons saved
        assert cli.main(["predict", "--publish", "--as-of", "2026-12-04"]) == 1
        held = pd.read_csv(ml / "forecasts_withheld.csv")
        assert len(held) > 0 and held["withheld_reason"].str.contains("already passed").all()
        assert not (ml / "forecasts_publish.csv").exists()
        # today just after the data end: forecasts are in the future -> published; stale withheld file removed
        assert cli.main(["predict", "--publish", "--as-of", "2025-10-01", "--max-change-pct", "0"]) == 0
        assert len(pd.read_csv(ml / "forecasts_publish.csv")) > 0 and not (ml / "forecasts_withheld.csv").exists()
        # the escape hatch still works
        (ml / "forecasts_publish.csv").unlink()
        assert cli.main(["predict", "--publish", "--as-of", "2026-12-04", "--no-future-check", "--max-change-pct", "0"]) == 0
        assert (ml / "forecasts_publish.csv").exists()
    finally:
        del os.environ["HIST_DATA_DIR"]
