from app.services.analytics import freshness_status, like_for_like, pct_change, summarize


def row(market, modal, mn=None, mx=None, district="D", variety="Other", grade="Local"):
    return {"district": district, "market": market, "variety": variety, "grade": grade,
            "min_price": mn, "max_price": mx, "modal_price": modal}


def test_pct_change_basic_and_edge_cases():
    assert pct_change(110, 100) == 10.0
    assert pct_change(90, 100) == -10.0
    assert pct_change(100, 0) is None
    assert pct_change(None, 100) is None
    assert pct_change(100, None) is None


def test_like_for_like_ignores_markets_missing_on_one_date():
    now = [row("A", 2940), row("B", 2702)]
    before = [row("A", 2800), row("C", 2000), row("D", 5000)]
    out = like_for_like(now, before)
    assert out["markets_compared"] == 1 and out["pct_change"] == 5.0
    assert out["avg_now"] == 2940 and out["avg_before"] == 2800


def test_like_for_like_matches_on_variety_and_grade_too():
    now = [row("A", 100, grade="FAQ")]
    before = [row("A", 50, grade="Local")]
    assert like_for_like(now, before)["pct_change"] is None


def test_like_for_like_no_overlap_or_no_previous():
    assert like_for_like([row("A", 1)], [])["pct_change"] is None
    assert like_for_like([row("A", 1)], [row("B", 1)])["markets_compared"] == 0


def test_summarize():
    s = summarize([row("A", 2940, 2780, 2980), row("B", 2702, 2640, 2770), row("C", None, 1, 2)])
    assert s["records"] == 3 and s["markets_reporting"] == 3
    assert s["avg_modal"] == 2821.0
    assert s["min_price"] == 1 and s["max_price"] == 2980
    assert s["highest_modal_market"] == {"market": "A", "price": 2940.0}
    assert s["lowest_modal_market"] == {"market": "B", "price": 2702.0}
    assert s["missing_price_rows"] == 1


def test_summarize_empty():
    s = summarize([])
    assert s["avg_modal"] is None and s["highest_modal_market"] is None


def test_freshness_status():
    assert freshness_status(None, 3) == "never"
    assert freshness_status(0.5, 3) == "fresh"
    assert freshness_status(4.0, 3) == "fresh"
    assert freshness_status(8, 3) == "delayed"
    assert freshness_status(30, 3) == "stale"


def test_weekly_report_uses_period_movements_not_absolute_prices(session_factory):
    from datetime import date, timedelta
    from app.models import MandiPrice
    from app.services.queries import Filters, weekly_market_report
    end = date(2026, 12, 14)
    rows = []
    for i in range(7):
        d_prev = end - timedelta(days=13-i)
        d_now = end - timedelta(days=6-i)
        rows.append(MandiPrice(record_hash=f"w{i}".ljust(64, "0"), price_date=d_prev, state="Rajasthan",
            district="Baran", market="Anta", commodity="Wheat", variety="", grade="",
            min_price=90, max_price=110, modal_price=100))
        rows.append(MandiPrice(record_hash=f"n{i}".ljust(64, "0"), price_date=d_now, state="Rajasthan",
            district="Baran", market="Anta", commodity="Wheat", variety="", grade="",
            min_price=120, max_price=140, modal_price=130))
    # Mustard has current-week records only: no false comparison is produced.
    rows.append(MandiPrice(record_hash="m".ljust(64, "0"), price_date=end, state="Rajasthan",
        district="Kota", market="Kota", commodity="Mustard", variety="", grade="",
        min_price=500, max_price=600, modal_price=550))
    with session_factory() as db:
        db.add_all(rows); db.commit()
        out = weekly_market_report(db, Filters(), end)
    wheat = next(r for r in out["rows"] if r["commodity"] == "Wheat")
    mustard = next(r for r in out["rows"] if r["commodity"] == "Mustard")
    assert wheat["previous_average"] == 100 and wheat["weekly_average"] == 130
    assert wheat["change_rupees"] == 30 and wheat["change_pct"] == 30
    assert wheat["direction"] == "increased"
    assert mustard["comparison_available"] is False and mustard["change_pct"] is None
    assert out["largest_increase"]["commodity"] == "Wheat"
    assert out["coverage"]["districts"] == 2


def test_weekly_percentage_extremes_only_rank_actual_direction(session_factory):
    from datetime import date, timedelta
    from app.models import MandiPrice
    from app.services.queries import Filters, weekly_market_report
    end = date(2026, 12, 14)
    rows = []
    for i in range(7):
        for offset, price in ((13-i, 100), (6-i, 110)):
            d = end - timedelta(days=offset)
            rows.append(MandiPrice(record_hash=f"p{i}{offset}".ljust(64, "0"), price_date=d,
                state="Rajasthan", district="Baran", market="Anta", commodity="Wheat",
                variety="", grade="", min_price=price, max_price=price, modal_price=price))
    with session_factory() as db:
        db.add_all(rows); db.commit()
        out = weekly_market_report(db, Filters(), end)
    assert out["largest_increase"]["commodity"] == "Wheat"
    assert out["most_increased_pct"]["commodity"] == "Wheat"
    assert out["largest_decrease"] is None and out["most_decreased_pct"] is None
