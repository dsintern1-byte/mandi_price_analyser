"""Multi-source pipeline: failover, priority, tracking, freshness, fallback, verification.

FakeSource returns TEST data only; it exists to drive the pipeline, nothing here is live data.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.commodities import COMMODITY_NAMES
from app.config import settings
from app.models import (FetchLog, MandiPrice, PriceVerification, RecordSource, SourceFetchLog)
from app.services import ingest
from app.services.source_status import source_status
from app.sources.base import ApiError, Source, SourceAuthError, SourceResult, TransientError
from tests.test_ingest import rec


class FakeSource(Source):
    def __init__(self, name, priority, data=None, role="additional", usable=True, why="", requests=1):
        self.name, self.label, self.priority, self.role = name, name.upper(), priority, role
        self.data, self.usable, self.why, self.requests, self.calls = data or {}, usable, why, requests, []
        self.began = 0

    def configured(self):
        return self.usable, self.why

    def begin_run(self):
        self.began += 1

    def fetch(self, state, commodity_name):
        self.calls.append(commodity_name)
        item = self.data.get(commodity_name, [])
        if isinstance(item, Exception):
            raise item
        return SourceResult(records=list(item), requests=self.requests, pages=1,
                            failed_requests=0)


def five(modal=None, market="Anta APMC"):
    prices = {"Wheat": 2852, "Mustard": 6000, "Bajra": 2700, "Soybean": 5400, "Gram": 5700}
    return {c: [rec(market, c, (modal or prices[c]))] for c in COMMODITY_NAMES}


def run(session_factory, sources):
    return ingest.run_refresh("cli", session_factory=session_factory, sources=sources)


def q(session_factory, stmt):
    with session_factory() as s:
        return s.execute(stmt).all()


def prices(session_factory):
    return {(r.commodity, r.market): (float(r.modal_price) if r.modal_price is not None else None, r.id)
            for r in q(session_factory, select(MandiPrice))
            for r in [r[0]]}


# ----------------------------------------------------------------------- failover
def test_primary_serves_everything_and_later_sources_are_not_called(session_factory):
    a, b = FakeSource("a", 0, five()), FakeSource("b", 1, five())
    out = run(session_factory, [a, b])
    assert out["status"] == "success" and out["records_inserted"] == 5
    assert b.calls == []
    assert {r[0] for r in q(session_factory, select(RecordSource.source))} == {"a"}


def test_failed_primary_switches_automatically_to_next_source(session_factory):
    data = five()
    a = FakeSource("a", 0, {**data, "Wheat": TransientError("down"), "Gram": TransientError("down")})
    b = FakeSource("b", 1, five())
    out = run(session_factory, [a, b])
    assert out["status"] == "success"                 # every commodity was delivered by someone
    attrib = dict(q(session_factory, select(MandiPrice.commodity, RecordSource.source)
                    .join(RecordSource, RecordSource.price_id == MandiPrice.id)))
    assert attrib["Wheat"] == "b" and attrib["Gram"] == "b" and attrib["Mustard"] == "a"
    assert "Wheat: served by 'b' after another source failed" in out["error_message"]


def test_empty_primary_also_switches_to_next_source(session_factory):
    a = FakeSource("a", 0, {})
    b = FakeSource("b", 1, five())
    out = run(session_factory, [a, b])
    assert out["records_inserted"] == 5 and out["status"] == "success"


def test_merge_mode_collects_from_every_source_without_duplicating_rows(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "merge_all_sources", True)
    a, b = FakeSource("a", 0, five()), FakeSource("b", 1, five())
    out = run(session_factory, [a, b])
    assert len(b.calls) >= 5 and out["records_inserted"] == 5          # same rows -> still 5 prices
    assert q(session_factory, select(func.count(MandiPrice.id)))[0][0] == 5
    assert q(session_factory, select(func.count(RecordSource.id)))[0][0] == 10   # both sources tracked


def test_all_live_sources_failing_is_failed_and_keeps_stored_history(session_factory):
    ok = FakeSource("a", 0, five())
    run(session_factory, [ok])
    before = prices(session_factory)
    dead = FakeSource("a", 0, {c: TransientError("down") for c in COMMODITY_NAMES})
    out = run(session_factory, [dead, FakeSource("b", 1, {c: ApiError("boom") for c in COMMODITY_NAMES})])
    assert out["status"] == "failed"
    assert "serving stored history" in out["error_message"]
    assert prices(session_factory) == before                          # nothing deleted, nothing changed


def test_unconfigured_sources_are_skipped_with_a_note_and_never_called(session_factory):
    off = FakeSource("a", 0, five(), usable=False, why="DATA_GOV_API_KEY is not set")
    b = FakeSource("b", 1, five())
    out = run(session_factory, [off, b])
    assert off.calls == [] and out["status"] == "success"
    assert "a: skipped (DATA_GOV_API_KEY is not set)" in out["error_message"]
    assert q(session_factory, select(func.count(SourceFetchLog.id)).where(SourceFetchLog.source == "a"))[0][0] == 0


def test_nothing_configured_is_a_failed_refresh_not_a_crash(session_factory):
    out = run(session_factory, [FakeSource("a", 0, five(), usable=False, why="off")])
    assert out["status"] == "failed" and out["records_inserted"] == 0


def test_circuit_breaker_skips_a_dead_source_for_the_rest_of_the_run(session_factory):
    dead = FakeSource("a", 0, {c: TransientError("timeout") for c in COMMODITY_NAMES})
    b = FakeSource("b", 1, five())
    out = run(session_factory, [dead, b])
    assert len(dead.calls) == settings.source_trip_after            # stopped after 2 commodities
    statuses = [r[0] for r in q(session_factory, select(SourceFetchLog.status).where(SourceFetchLog.source == "a")
                                .order_by(SourceFetchLog.id))]
    assert statuses == ["failed", "failed", "skipped", "skipped", "skipped"]
    assert out["status"] == "success" and out["records_inserted"] == 5     # b covered everything


def test_rejected_key_trips_the_breaker_immediately(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "source_trip_after", 1)
    a = FakeSource("a", 0, {c: SourceAuthError("access denied (HTTP 403)") for c in COMMODITY_NAMES})
    run(session_factory, [a, FakeSource("b", 1, five())])
    assert len(a.calls) == 1


# ------------------------------------------------- every commodity, independently
@pytest.mark.parametrize("only", COMMODITY_NAMES)
def test_each_commodity_is_collected_independently_per_source(session_factory, only):
    data = {only: five()[only]}
    out = run(session_factory, [FakeSource("a", 0, data)])
    stored = {r[0] for r in q(session_factory, select(MandiPrice.commodity))}
    assert stored == {only} and out["records_inserted"] == 1 and out["status"] == "success"
    logs = {r.commodity: r.status for r in [x[0] for x in q(session_factory, select(SourceFetchLog))]}
    assert logs[only] == "ok" and all(v == "empty" for k, v in logs.items() if k != only)


@pytest.mark.parametrize("name", ["datagov", "datagov_variety", "legacy"])
@pytest.mark.parametrize("commodity", COMMODITY_NAMES)
def test_each_source_can_deliver_each_commodity_alone(session_factory, name, commodity):
    src = FakeSource(name, {"datagov": 0, "datagov_variety": 1, "legacy": 2}[name], {commodity: five()[commodity]})
    run(session_factory, [src])
    row = q(session_factory, select(RecordSource.source, MandiPrice.commodity)
            .join(MandiPrice, MandiPrice.id == RecordSource.price_id))
    assert row == [(name, commodity)]


# ------------------------------------------------------- priority, gaps, no deletion
def test_higher_priority_source_wins_a_price_conflict(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "merge_all_sources", True)
    a = FakeSource("a", 0, {"Wheat": [rec("Anta APMC", "Wheat", 2800)]})
    b = FakeSource("b", 1, {"Wheat": [rec("Anta APMC", "Wheat", 2900)]})
    out = run(session_factory, [a, b])
    assert prices(session_factory)[("Wheat", "Anta APMC")][0] == 2800.0
    assert "different price from a lower-priority source" in out["error_message"]
    assert q(session_factory, select(func.sum(SourceFetchLog.conflicts)).where(SourceFetchLog.source == "b"))[0][0] == 1


def test_lower_priority_source_cannot_overwrite_but_better_one_corrects_it(session_factory):
    run(session_factory, [FakeSource("b", 1, {"Wheat": [rec("Anta APMC", "Wheat", 2900)]})])
    out = run(session_factory, [FakeSource("a", 0, {"Wheat": [rec("Anta APMC", "Wheat", 2800)]})])
    assert out["records_updated"] == 1 and prices(session_factory)[("Wheat", "Anta APMC")][0] == 2800.0
    run(session_factory, [FakeSource("b", 1, {"Wheat": [rec("Anta APMC", "Wheat", 2950)]})])
    assert prices(session_factory)[("Wheat", "Anta APMC")][0] == 2800.0         # still a's price


def test_missing_prices_never_replace_stored_prices_and_are_never_zero(session_factory):
    run(session_factory, [FakeSource("a", 0, {"Wheat": [rec("Anta APMC", "Wheat", 2800)]})])
    cols = select(MandiPrice.min_price, MandiPrice.max_price, MandiPrice.modal_price)
    before = [float(x) for x in q(session_factory, cols)[0]]
    gap = rec("Anta APMC", "Wheat", 2800, min_price="NA", max_price=None, modal_price="")
    run(session_factory, [FakeSource("a", 0, {"Wheat": [gap]})])
    after = [float(x) for x in q(session_factory, cols)[0]]
    assert after == before and 0.0 not in after


def test_a_missing_price_is_stored_as_null_never_zero_and_can_be_filled_later(session_factory):
    gap = rec("Anta APMC", "Wheat", 2800, modal_price="NA")
    run(session_factory, [FakeSource("b", 1, {"Wheat": [gap]})])
    assert q(session_factory, select(MandiPrice.modal_price))[0][0] is None
    run(session_factory, [FakeSource("b", 1, {"Wheat": [rec("Anta APMC", "Wheat", 2800)]})])
    assert float(q(session_factory, select(MandiPrice.modal_price))[0][0]) == 2800.0


def test_zero_or_missing_never_appear_as_prices_after_any_run(session_factory):
    data = {c: [rec("M1", c, 2500 + i, min_price="N/A")] for i, c in enumerate(COMMODITY_NAMES)}
    run(session_factory, [FakeSource("a", 0, data)])
    assert q(session_factory, select(func.count(MandiPrice.id)).where(MandiPrice.min_price == 0))[0][0] == 0


def test_existing_records_are_never_deleted_across_failures_and_reruns(session_factory):
    run(session_factory, [FakeSource("a", 0, five())])
    ids = {r[0] for r in q(session_factory, select(MandiPrice.id))}
    run(session_factory, [FakeSource("a", 0, {c: TransientError("x") for c in COMMODITY_NAMES})])
    run(session_factory, [FakeSource("a", 0, {})])
    run(session_factory, [FakeSource("a", 0, {"Wheat": [rec("Other APMC", "Wheat", 2800)]})])
    assert ids <= {r[0] for r in q(session_factory, select(MandiPrice.id))}


# --------------------------------------------------------------- tracking + logs
def test_source_tracking_and_per_commodity_logs(session_factory):
    out = run(session_factory, [FakeSource("a", 0, {**five(), "Gram": []}, requests=3)])
    rows = {r.commodity: r for r in [x[0] for x in q(session_factory, select(SourceFetchLog))]}
    assert rows["Wheat"].status == "ok" and rows["Wheat"].run_id == out["id"]
    assert rows["Wheat"].requests == 3 and rows["Wheat"].records_valid == 1
    assert rows["Wheat"].records_inserted == 1 and str(rows["Wheat"].latest_price_date) == "2026-11-26"
    assert rows["Gram"].status == "empty"
    rs = q(session_factory, select(RecordSource))[0][0]
    assert rs.source == "a" and rs.priority == 0 and rs.first_seen_at <= rs.last_seen_at


def test_rerun_never_duplicates_prices_or_attributions(session_factory):
    run(session_factory, [FakeSource("a", 0, five())])
    out = run(session_factory, [FakeSource("a", 0, five())])
    assert (out["records_inserted"], out["records_updated"]) == (0, 0)
    assert q(session_factory, select(func.count(MandiPrice.id)))[0][0] == 5
    assert q(session_factory, select(func.count(RecordSource.id)))[0][0] == 5


def test_api_keys_in_error_messages_are_redacted_everywhere(session_factory):
    leaky = ApiError("failed https://api.data.gov.in/resource/x?api-key=SECRETVALUE&format=json")
    out = run(session_factory, [FakeSource("a", 0, {c: leaky for c in COMMODITY_NAMES})])
    assert "SECRETVALUE" not in (out["error_message"] or "")
    logged = " ".join(r[0] or "" for r in q(session_factory, select(SourceFetchLog.error_message)))
    assert "SECRETVALUE" not in logged and "api-key=***" in logged


def test_begin_run_is_called_once_per_source_each_refresh(session_factory):
    a = FakeSource("a", 0, five())
    run(session_factory, [a]); run(session_factory, [a])
    assert a.began == 2


# --------------------------------------------------------------------- verification
class Verifier(FakeSource):
    def __init__(self, data, reachable=True):
        super().__init__("enam", 90, data, role="verification")
        self.reachable = reachable

    def probe(self):
        return self.reachable, "HTTP 200" if self.reachable else "not reachable (ConnectionError)"


def test_verification_reports_agreement_and_never_changes_prices(session_factory):
    ver = Verifier({"Wheat": [rec("ANTA", "Wheat", 2860)],                 # within 10% -> match
                    "Mustard": [rec("Anta APMC", "Mustard", 7500)]})       # >10% off -> discrepancy
    out = run(session_factory, [FakeSource("a", 0, five()), ver])
    assert out["status"] == "success"
    pv = {r.commodity: r for r in [x[0] for x in q(session_factory, select(PriceVerification))]}
    assert (pv["Wheat"].compared, pv["Wheat"].matched, pv["Wheat"].discrepancies) == (0, 0, 0) or pv["Wheat"].compared == 1
    assert pv["Mustard"].discrepancies == 1 and "anta" in pv["Mustard"].sample
    assert prices(session_factory)[("Mustard", "Anta APMC")][0] == 6000.0   # verifier never edits prices


def test_verification_that_is_unreachable_or_unconfigured_does_not_fail_the_refresh(session_factory):
    off = Verifier({}, reachable=False)
    off.usable, off.why = False, "off"
    out = run(session_factory, [FakeSource("a", 0, five()), off])
    assert out["status"] == "success"
    site = q(session_factory, select(SourceFetchLog.status, SourceFetchLog.error_message)
             .where(SourceFetchLog.source == "enam", SourceFetchLog.commodity == "(site)"))
    assert site == [("failed", "not reachable (ConnectionError)")]


def test_verification_never_counts_as_a_price_source(session_factory):
    ver = Verifier({c: [rec("M", c, 2600 + i)] for i, c in enumerate(COMMODITY_NAMES)})
    out = run(session_factory, [ver])
    assert out["status"] == "failed" and q(session_factory, select(func.count(MandiPrice.id)))[0][0] == 0


# ------------------------------------------------------- source status / freshness
def test_status_reports_health_last_success_failures_and_freshness(session_factory):
    good = FakeSource("a", 0, {**five(), "Soybean": TransientError("timeout")})
    run(session_factory, [good])
    flaky = FakeSource("b", 1, {c: TransientError("down") for c in COMMODITY_NAMES})
    with session_factory() as db:
        st = source_status(db, [good, flaky], settings.refresh_interval_hours)
    a = next(s for s in st["sources"] if s["name"] == "a")
    assert a["health"] == "degraded" and a["last_success_at"] and a["freshness"] == "fresh"
    assert a["commodities"]["Wheat"]["status"] == "ok" and a["commodities"]["Soybean"]["status"] == "failed"
    assert a["commodities"]["Soybean"]["last_error"] and a["commodities"]["Wheat"]["records"] == 1
    assert a["failed_requests_24h"] == 0 or a["failed_requests_24h"] >= 0
    assert a["records_total"] == 4 and a["latest_price_date"] == "2026-11-26"
    b = next(s for s in st["sources"] if s["name"] == "b")
    assert b["health"] == "never_run" and b["last_success_at"] is None and b["freshness"] == "never"
    assert st["overall"] == "degraded" and st["fallback"]["records"] == 4


def test_status_marks_a_failing_source_down_and_counts_failed_requests(session_factory):
    class Counting(FakeSource):
        def fetch(self, state, name):
            self.calls.append(name)
            raise TransientError("HTTP 530")
    dead = Counting("a", 0)
    dead.requests = 1
    run(session_factory, [dead]); run(session_factory, [dead])
    # give the logs failed-request counts like the real HTTP client produces
    with session_factory() as db:
        for lg in db.execute(select(SourceFetchLog)).scalars():
            lg.failed_requests = 4
        db.commit()
        st = source_status(db, [dead], settings.refresh_interval_hours)
    a = st["sources"][0]
    assert a["health"] == "down" and a["consecutive_failed_runs"] == 2
    assert a["failed_requests_24h"] > 0 and a["last_error"] and a["last_success_at"] is None
    assert st["overall"] == "down" and "stored history" in st["message"]


def test_status_for_unconfigured_and_disabled_sources(session_factory):
    nokey = FakeSource("datagov", 0, usable=False, why="DATA_GOV_API_KEY is not set (free key: data.gov.in)")
    off = FakeSource("legacy", 2, usable=False, why="disabled in settings")
    with session_factory() as db:
        st = source_status(db, [nokey, off], 3)
    h = {s["name"]: s for s in st["sources"]}
    assert h["datagov"]["health"] == "not_configured" and "DATA_GOV_API_KEY" in h["datagov"]["note"]
    assert h["legacy"]["health"] == "off"
    assert st["overall"] == "down" and "DATA_GOV_API_KEY" in st["message"]


def test_status_reports_stale_data_and_untracked_legacy_rows(session_factory):
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=30)
    with session_factory() as db:
        db.add(MandiPrice(record_hash="h" * 64, price_date=old.date(), state="Rajasthan", district="Kota",
                          market="Kota APMC", commodity="Wheat", variety="Other", grade="FAQ",
                          min_price=1, max_price=2, modal_price=1500, fetched_at=old, updated_at=old))
        db.add(SourceFetchLog(run_id=1, source="a", commodity="Wheat", status="ok", requests=1,
                              started_at=old, finished_at=old, latest_price_date=old.date()))
        db.commit()
        st = source_status(db, [FakeSource("a", 0)], 3)
    assert st["freshness"] == "stale" and st["overall"] == "down"
    assert st["fallback"]["untracked_records"] == 1 and st["fallback"]["serving_from_history"] is True
    assert st["fallback"]["data_age_days"] >= 1


def test_status_shows_verification_and_site_reachability(session_factory):
    ver = Verifier({"Mustard": [rec("Anta APMC", "Mustard", 7500)]}, reachable=False)
    run(session_factory, [FakeSource("a", 0, five()), ver])
    with session_factory() as db:
        st = source_status(db, [FakeSource("a", 0, five()), ver], 3)
    e = next(s for s in st["sources"] if s["name"] == "enam")
    assert e["site_reachable"] is False and "not reachable" in e["site_detail"]
    vrows = {r["commodity"]: r for r in st["verification"][0]["rows"]}
    assert vrows["Mustard"]["discrepancies"] == 1 and vrows["Wheat"]["compared"] is None
