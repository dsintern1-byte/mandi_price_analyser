"""Tests for app.historical. A fake HTTP session stands in for data.gov.in: these tests prove the
collector's logic (paging, retries, dedupe, validation, retention safety), not the live API."""
import csv
import hashlib
from datetime import date

import pytest
import requests

from app.historical import ml_prep, retention
from app.historical.client import (ApiError, AuthError, FilterIgnoredError, HistClient, TransientError)
from app.historical.collector import collect
from app.historical.commodities import BY_NAME, normalize, resolve
from app.historical.probe import run_probe, sample_dates
from app.historical.settings import ConfigError, HistSettings, load_settings
from app.historical.store import Checkpoint, CsvStore, read_csv, run_lock
from app.historical.validate import validate_row

WHEAT, BAJRA, MAIZE = BY_NAME["Wheat"], BY_NAME["Bajra"], BY_NAME["Maize"]


# ----------------------------------------------------------------------------- helpers
class Resp:
    def __init__(self, status=200, payload=None, headers=None, bad_json=False):
        self.status_code, self._p, self.headers, self._bad = status, payload, headers or {}, bad_json

    def json(self):
        if self._bad:
            raise ValueError("not json")
        return self._p


class FakeSession:
    """handler(params) -> Resp | Exception. Records every call."""
    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        out = self.handler(dict(params or {}))
        if isinstance(out, Exception):
            raise out
        return out


def make_row(day, market="Jaipur", commodity="Wheat", lo="2400", hi="2800", modal="2600", state="Rajasthan",
             variety="Other", grade="FAQ", district="Jaipur"):
    return {"State": state, "District": district, "Market": market, "Commodity": commodity,
            "Variety": variety, "Grade": grade, "Arrival_Date": day.strftime("%d/%m/%Y"),
            "Min_Price": lo, "Max_Price": hi, "Modal_Price": modal}


def day_of(params):
    for k, v in params.items():
        if k.lower().endswith("arrival_date]"):
            d, m, y = v.split("/")
            return date(int(y), int(m), int(d))


@pytest.fixture()
def cfg(tmp_path):
    return HistSettings(api_key="SECRETKEY", data_dir=tmp_path / "hist", request_delay=0, backoff_seconds=0,
                        retries=2, max_consecutive_failures=3, ml_min_rows=3, ml_min_days=2)


def client_for(cfg, handler):
    s = FakeSession(handler)
    return HistClient(cfg, session=s, sleep=lambda *_: None), s


# ----------------------------------------------------------------------------- commodities / settings
def test_commodity_aliases_and_unsupported():
    assert normalize("Bajra(Pearl Millet/Cumbu)") == "Bajra"
    assert normalize("MAIZE") == "Maize"
    assert normalize("Maize Seed") is None and normalize("Gram Dal") is None
    assert normalize("Black Gram (Urd Beans)(Whole)") is None and normalize("Green Gram (Moong)(Whole)") is None
    assert normalize("Soyabean") == "Soybean" and normalize("Rapeseed & Mustard") == "Mustard"
    assert normalize("Bengal Gram(Gram)(Whole)") == "Gram" and normalize("Chana") == "Gram"
    with pytest.raises(ValueError):
        resolve(["Rice"])


def test_settings_from_env_and_validation(tmp_path):
    c = load_settings(env={"DATA_GOV_API_KEY": "k", "HIST_START_DATE": "2025-01-01", "HIST_RETENTION_KEEP_DAYS": "400",
                           "HIST_RETENTION_DELETE_AFTER": "12-26", "HIST_RETENTION_BACKUP": "false"},
                      dotenv_path=tmp_path / "none.env")
    assert c.api_key == "k" and c.start_date == date(2025, 1, 1) and c.retention_keep_days == 400
    assert c.retention_backup is False
    with pytest.raises(ConfigError):
        load_settings(env={"HIST_START_DATE": "01-01-2025"}, dotenv_path=tmp_path / "none.env")
    with pytest.raises(ConfigError):
        load_settings(env={"HIST_RETENTION_DELETE_AFTER": "26/12"}, dotenv_path=tmp_path / "none.env")


# ----------------------------------------------------------------------------- validation
D = date(2025, 3, 10)


def test_validate_accepts_good_row_and_key_spellings():
    ok = validate_row(make_row(D), state="Rajasthan", expected_commodity=WHEAT, expected_date=D)
    assert ok.ok and ok.row["date"] == "2025-03-10" and ok.row["modal_price"] == "2600"
    lower = {k.lower(): v for k, v in make_row(D).items()}
    assert validate_row(lower, state="Rajasthan", expected_commodity=WHEAT, expected_date=D).ok


@pytest.mark.parametrize("kw,reason", [
    ({"state": "Gujarat"}, "wrong_state"),
    ({"commodity": "Maize"}, "commodity_mismatch"),
    ({"commodity": "Rice"}, "unsupported_commodity"),
    ({"modal": "26"}, "price_out_of_range"),         # Rs/kg mistaken for Rs/quintal
    ({"modal": ""}, "price_missing"),
    ({"modal": "abc"}, "price_non_numeric"),
    ({"modal": "0"}, "price_non_positive"),
    ({"market": " "}, "missing_market"),
])
def test_validate_rejects(kw, reason):
    got = validate_row(make_row(D, **kw), state="Rajasthan", expected_commodity=WHEAT, expected_date=D)
    assert not got.ok and got.reason == reason


def test_validate_rejects_wrong_date():
    got = validate_row(make_row(date(2025, 3, 9)), state="Rajasthan", expected_commodity=WHEAT, expected_date=D)
    assert got.reason == "date_mismatch"


# ----------------------------------------------------------------------------- client
def test_pagination_follows_rows_returned_when_server_caps_limit(cfg):
    rows = [make_row(D, market=f"M{i}") for i in range(5)]

    def handler(p):
        off = p["offset"]
        return Resp(200, {"total": 5, "records": rows[off:off + 2]})   # server caps at 2 per page
    client, s = client_for(cfg, handler)
    got = client.fetch_day(WHEAT, D)
    assert len(got.records) == 5 and got.pages == 3
    assert all(c["filters[Arrival_Date]"] == "10/03/2025" for c in s.calls)   # date filter always sent


def test_retries_transient_then_succeeds_and_key_is_redacted(cfg):
    n = {"i": 0}

    def handler(p):
        n["i"] += 1
        if n["i"] == 1:
            return Resp(503)
        if n["i"] == 2:
            return requests.exceptions.ConnectionError("boom https://x/y?api-key=SECRETKEY&z=1")
        return Resp(200, {"total": 1, "records": [make_row(D)]})
    client, _ = client_for(cfg, handler)
    assert len(client.fetch_day(WHEAT, D).records) == 1 and client.failed_requests == 2


def test_gives_up_after_retries_without_leaking_key(cfg):
    client, s = client_for(cfg, lambda p: requests.exceptions.ConnectionError("x ?api-key=SECRETKEY"))
    with pytest.raises(TransientError) as e:
        client.fetch_day(WHEAT, D)
    assert "SECRETKEY" not in str(e.value) and len(s.calls) == cfg.retries + 1


def test_auth_error_is_not_retried(cfg):
    client, s = client_for(cfg, lambda p: Resp(403))
    with pytest.raises(AuthError):
        client.fetch_day(WHEAT, D)
    assert len(s.calls) == 1


def test_non_json_and_error_payload_are_errors(cfg):
    client, _ = client_for(cfg, lambda p: Resp(200, bad_json=True))
    with pytest.raises(TransientError):
        client.fetch_day(WHEAT, D)
    client, _ = client_for(cfg, lambda p: Resp(200, {"status": "error", "message": "bad api-key=SECRETKEY"}))
    with pytest.raises(ApiError) as e:
        client.fetch_day(WHEAT, D)
    assert "SECRETKEY" not in str(e.value)


def test_ignored_date_filter_is_detected(cfg):
    other = [make_row(date(2020, 1, 1))] * 3
    client, _ = client_for(cfg, lambda p: Resp(200, {"total": 3, "records": other}))
    with pytest.raises(FilterIgnoredError):
        client.fetch_day(WHEAT, D)


def test_incomplete_day_is_never_returned(cfg):
    rows = [make_row(D, market=f"M{i}") for i in range(4)]

    def handler(p):
        if p["offset"] == 0:
            return Resp(200, {"total": 4, "records": rows[:2]})
        return Resp(500)
    client, _ = client_for(cfg, handler)
    with pytest.raises(TransientError):
        client.fetch_day(WHEAT, D)


def test_bajra_tries_alternate_spelling_then_remembers(cfg):
    def handler(p):
        name = p["filters[Commodity]"]
        recs = [make_row(D, commodity="Bajra(Pearl Millet/Cumbu)", modal="2200", lo="2000", hi="2400")] \
            if name == "Bajra" else []
        return Resp(200, {"total": len(recs), "records": recs})
    client, s = client_for(cfg, handler)
    assert len(client.fetch_day(BAJRA, D).records) == 1
    first = len(s.calls)
    client.fetch_day(BAJRA, D)
    assert len(s.calls) - first == 1          # learned spelling is used directly


# ----------------------------------------------------------------------------- store
def test_store_dedupes_preserves_and_logs_conflicts(cfg):
    st = CsvStore(cfg)
    good = validate_row(make_row(D), state="Rajasthan").row
    assert st.add_rows([good], "t").added == 1
    r2 = st.add_rows([good], "t")
    assert (r2.added, r2.duplicates) == (0, 1)
    changed = dict(good, modal_price="2700")
    r3 = st.add_rows([changed], "t")
    assert (r3.added, r3.conflicts) == (0, 1)
    assert read_csv(st.partition_path("Wheat", 2025))[0]["modal_price"] == "2600"   # existing row kept
    st.add_rows([changed], "t")                                                      # same conflict not re-logged
    assert len(read_csv(cfg.quality_dir / "conflicts.csv")) == 1
    assert not list(cfg.prices_dir.glob("*.tmp"))


def test_store_adds_to_existing_file_without_touching_old_rows(cfg):
    st = CsvStore(cfg)
    a = validate_row(make_row(D), state="Rajasthan").row
    b = validate_row(make_row(date(2025, 3, 11), market="Kota", district="Kota"), state="Rajasthan").row
    st.add_rows([a], "t", "2025-01-01T00:00:00Z")
    st.add_rows([b], "t", "2025-06-01T00:00:00Z")
    rows = read_csv(st.partition_path("Wheat", 2025))
    assert len(rows) == 2 and rows[0]["fetched_at"] == "2025-01-01T00:00:00Z"


def test_run_lock_blocks_second_run(cfg):
    with run_lock(cfg):
        with pytest.raises(RuntimeError):
            with run_lock(cfg):
                pass
    with run_lock(cfg):
        pass


# ----------------------------------------------------------------------------- collector
def server(days_with_data, fail_days=()):
    def handler(p):
        day = day_of(p)
        if day in fail_days:
            return Resp(500)
        recs = []
        if day in days_with_data:
            c = p["filters[Commodity]"]
            recs = [make_row(day, market="Jaipur", commodity=c), make_row(day, market="Kota", district="Kota", commodity=c)]
        return Resp(200, {"total": len(recs), "records": recs})
    return handler


def test_collect_stores_resumes_and_is_idempotent(cfg):
    days = {date(2025, 3, 10), date(2025, 3, 12)}
    client, s = client_for(cfg, server(days))
    st = CsvStore(cfg)
    r = collect(cfg, client, st, (WHEAT,), date(2025, 3, 10), date(2025, 3, 12), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.verdict == "COMPLETE" and (r.pairs_ok, r.pairs_empty) == (2, 1) and r.stored.added == 4
    n = len(s.calls)
    r2 = collect(cfg, client, st, (WHEAT,), date(2025, 3, 10), date(2025, 3, 12), sleep=lambda *_: None, progress=lambda *_: None)
    assert r2.pairs_skipped == 3 and len(s.calls) == n                      # resume: no requests
    r3 = collect(cfg, client, st, (WHEAT,), date(2025, 3, 10), date(2025, 3, 12), force=True, sleep=lambda *_: None, progress=lambda *_: None)
    assert r3.stored.added == 0 and r3.stored.duplicates == 4              # no duplicate rows
    assert len(st.read_all()) == 4


def test_collect_failed_days_are_partial_then_retried(cfg):
    days = {date(2025, 3, 10), date(2025, 3, 11)}
    client, _ = client_for(cfg, server(days, fail_days={date(2025, 3, 11)}))
    st = CsvStore(cfg)
    r = collect(cfg, client, st, (WHEAT,), date(2025, 3, 10), date(2025, 3, 11), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.verdict == "PARTIAL" and r.pairs_failed == 1 and Checkpoint(cfg).status(date(2025, 3, 11), "Wheat") == "failed"
    client2, _ = client_for(cfg, server(days))
    r2 = collect(cfg, client2, st, (WHEAT,), date(2025, 3, 10), date(2025, 3, 11), sleep=lambda *_: None, progress=lambda *_: None)
    assert r2.verdict == "COMPLETE" and r2.pairs_skipped == 1 and r2.stored.added == 2


def test_collect_aborts_after_consecutive_failures(cfg):
    client, s = client_for(cfg, lambda p: Resp(500))
    r = collect(cfg, client, CsvStore(cfg), (WHEAT,), date(2025, 3, 1), date(2025, 3, 30), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.verdict == "ABORTED" and r.pairs_failed == cfg.max_consecutive_failures


def test_collect_aborts_on_auth_and_never_claims_success_without_rows(cfg):
    client, _ = client_for(cfg, lambda p: Resp(401))
    r = collect(cfg, client, CsvStore(cfg), (WHEAT,), date(2025, 3, 1), date(2025, 3, 2), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.verdict == "ABORTED" and "AuthError" in r.aborted
    client, _ = client_for(cfg, server(set()))
    r = collect(cfg, client, CsvStore(cfg), (MAIZE,), date(2025, 3, 1), date(2025, 3, 3), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.verdict == "NO DATA" and CsvStore(cfg).read_all() == []


def test_collect_rejects_bad_rows_and_logs_them(cfg):
    def handler(p):
        day = day_of(p)
        recs = [make_row(day), make_row(day, market="Bad", modal="26"), make_row(day, state="Gujarat", market="G")]
        return Resp(200, {"total": 3, "records": recs})
    client, _ = client_for(cfg, handler)
    r = collect(cfg, client, CsvStore(cfg), (WHEAT,), date(2025, 3, 10), date(2025, 3, 10), sleep=lambda *_: None, progress=lambda *_: None)
    assert r.stored.added == 1 and r.rejected == {"price_out_of_range": 1, "wrong_state": 1}
    assert len(read_csv(cfg.quality_dir / "rejected.csv")) == 2


# ----------------------------------------------------------------------------- ml prep
def _seed(cfg, rows):
    st = CsvStore(cfg)
    st.add_rows([validate_row(r, state="Rajasthan").row for r in rows], "t")
    return st


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_ml_prep_rejects_flags_and_reports_readiness(cfg):
    base = date(2025, 3, 10)
    rows = [make_row(date(2025, 3, 10 + i), market=f"M{j}", district=f"D{j}") for i in range(3) for j in range(2)]
    rows.append(make_row(base, market="Inverted", district="X", lo="3000", hi="2500", modal="2700"))   # min > max
    rows.append(make_row(base, market="Spike", district="Y", lo="5000", hi="5200", modal="5100"))      # ~2x month median
    st = _seed(cfg, rows)
    before = {p.name: _sha(p) for p in st.partitions()}
    rep = ml_prep.prepare(cfg, st)
    assert rep["rejected_by_reason"] == {"min_above_max": 1}
    assert rep["flagged_outlier_rows"] == 1 and rep["training_rows"] == 6
    w = rep["commodities"]["Wheat"]
    assert w["ml_ready"] and w["distinct_dates"] == 3
    assert not rep["commodities"]["Maize"]["ml_ready"] and not rep["all_ready"]     # no Maize rows: NOT READY
    assert {p.name: _sha(p) for p in st.partitions()} == before                      # raw CSVs untouched
    train = read_csv(cfg.ml_dir / "training_dataset.csv")
    assert {"year", "month", "day_of_week", "day_of_year"} <= set(train[0])
    assert len(read_csv(cfg.ml_dir / "daily_commodity_summary.csv")) == 3
    assert (cfg.ml_dir / "quality_report.md").exists()


def test_ml_prep_on_empty_store_is_not_ready(cfg):
    rep = ml_prep.prepare(cfg)
    assert rep["training_rows"] == 0 and not rep["all_ready"]


# ----------------------------------------------------------------------------- retention
def _old_and_new(cfg):
    rows = [make_row(date(2024, 5, 1), market="Old1"), make_row(date(2024, 12, 20), market="Old2"),
            make_row(date(2025, 6, 1), market="Keep1"), make_row(date(2026, 11, 1), market="Keep2")]
    return _seed(cfg, rows)


def test_retention_blocked_before_trigger_date_and_deletes_nothing(cfg):
    st = _old_and_new(cfg)
    plan = retention.make_plan(cfg, date(2026, 12, 2))
    assert not plan.allowed and plan.trigger == date(2026, 12, 26)
    # cutoff = today - 730d = 2024-12-02: only the May-2024 row is older; 2024-12-20 is not (yet) eligible
    assert plan.eligible_rows == 1 and plan.cutoff == date(2024, 12, 2)
    with pytest.raises(retention.RetentionError, match="not allowed before"):
        retention.apply_plan(cfg, plan.token, date(2026, 12, 2))
    assert len(st.read_all()) == 4


def test_retention_requires_matching_token_then_deletes_only_eligible_with_backup(cfg):
    st = _old_and_new(cfg)
    today = date(2026, 12, 26)
    plan = retention.make_plan(cfg, today)
    assert plan.allowed and plan.eligible_rows == 2
    with pytest.raises(retention.RetentionError, match="token"):
        retention.apply_plan(cfg, "wrong", today)
    with pytest.raises(retention.RetentionError, match="token"):
        retention.apply_plan(cfg, "", today)
    assert len(st.read_all()) == 4
    res = retention.apply_plan(cfg, plan.token, today)
    assert res["deleted_rows"] == 2
    left = {r["market"] for r in st.read_all()}
    assert left == {"Keep1", "Keep2"}
    assert (cfg.backup_dir).exists() and any(cfg.backup_dir.rglob("wheat_2024.csv"))      # backup copy
    assert not st.partition_path("Wheat", 2024).exists()                                  # emptied file removed
    assert (cfg.state_dir / "retention_log.csv").exists()


def test_retention_token_goes_stale_when_data_changes(cfg):
    st = _old_and_new(cfg)
    today = date(2026, 12, 27)
    token = retention.make_plan(cfg, today).token
    st.add_rows([validate_row(make_row(date(2024, 6, 1), market="Late"), state="Rajasthan").row], "t")
    with pytest.raises(retention.RetentionError, match="token"):
        retention.apply_plan(cfg, token, today)
    assert len(st.read_all()) == 5


def test_retention_nothing_eligible(cfg):
    _seed(cfg, [make_row(date(2026, 11, 1))])
    with pytest.raises(retention.RetentionError, match="nothing"):
        retention.apply_plan(cfg, retention.make_plan(cfg, date(2026, 12, 26)).token, date(2026, 12, 26))


def test_retention_is_configurable(cfg):
    from dataclasses import replace
    c2 = replace(cfg, retention_delete_after="01-15", retention_keep_days=30, retention_backup=False)
    _old_and_new(c2)
    plan = retention.make_plan(c2, date(2026, 1, 20))
    assert plan.allowed and plan.cutoff == date(2025, 12, 21) and plan.eligible_rows == 3
    retention.apply_plan(c2, plan.token, date(2026, 1, 20))
    assert not c2.backup_dir.exists()


# ----------------------------------------------------------------------------- probe
def test_sample_dates_cover_each_year_on_weekdays():
    ds = sample_dates(date(2026, 12, 2), date(2024, 1, 1))
    assert {d.year for d in ds} == {2024, 2025, 2026} and all(d.weekday() < 5 for d in ds)


def test_probe_reports_per_year_availability_honestly(cfg, tmp_path):
    def handler(p):
        day = day_of(p)
        if day is None:                                     # connectivity request (no date)
            return Resp(200, {"total": 1, "records": [make_row(date(2026, 11, 30))]})
        recs = [make_row(day, commodity=p["filters[Commodity]"])] if day.year >= 2026 else []
        return Resp(200, {"total": len(recs), "records": recs})
    client, _ = client_for(cfg, handler)
    lines = []
    rep = run_probe(cfg, client, (WHEAT,), date(2026, 12, 2), check_mirror=False, out=lines.append)
    assert rep["connectivity"] == "ok"
    assert rep["years"] == {"2024": "NO RECORDS IN SAMPLES", "2025": "NO RECORDS IN SAMPLES", "2026": "RECORDS FOUND"}


def test_probe_without_key_does_not_call_the_api(tmp_path):
    cfg = HistSettings(api_key="", data_dir=tmp_path / "h")
    client, s = client_for(cfg, lambda p: Resp(200, {"records": []}))
    rep = run_probe(cfg, client, (WHEAT,), date(2026, 12, 2), check_mirror=False, out=lambda *_: None)
    assert rep["connectivity"] == "no_api_key" and s.calls == []


# ----------------------------------------------------------------------------- probe isolation
def _mirror_row(day, commodity="Wheat"):
    return {"state": "Rajasthan", "district": "Jaipur", "market": "Jaipur", "commodity": commodity, "variety": "Other",
            "grade": "FAQ", "arrival_date": day.isoformat(), "min_price": "2400", "max_price": "2800",
            "modal_price": "2600"}


def _mirror_session(today, old_ok=False):
    def handler(p):
        day = date.fromisoformat(p["date"])
        if (today - day).days > 30 and not old_ok:
            return Resp(400, {"error": {"message": "date must be within the last 30 days"}})
        return Resp(200, {"data": [_mirror_row(day)]})
    return FakeSession(handler)


def test_datagov_crash_does_not_stop_dharun(cfg):
    today = date(2026, 12, 2)

    class Boom(FakeSession):
        def get(self, *a, **k):
            raise RuntimeError("boom")
    client = HistClient(cfg, session=Boom(lambda p: None), sleep=lambda s: None)
    rep = run_probe(cfg, client, (WHEAT,), today, mirror_session=_mirror_session(today), out=lambda *_: None)
    assert rep["datagov"]["status"] == "NOT_WORKING"
    assert rep["dharun"]["status"] == "WORKING"
    assert "CONFIRMED" in rep["dharun"]["limit_30_days"] and rep["dharun"]["limit_30_days"].startswith("CONFIRMED")


def test_dharun_failure_does_not_stop_datagov(cfg):
    today = date(2026, 12, 2)

    def handler(p):
        day = day_of(p)
        return Resp(200, {"total": 1, "records": [make_row(day or date(2026, 11, 30))]})
    client, _ = client_for(cfg, handler)

    class Down:
        def get(self, *a, **k):
            raise requests.exceptions.ConnectionError("dns failure")
    rep = run_probe(cfg, client, (WHEAT,), today, mirror_session=Down(), out=lambda *_: None)
    assert rep["datagov"]["status"] == "WORKING" and rep["dharun"]["status"] == "NOT_WORKING"
    assert rep["dharun"]["checks"]["recent"]["error"]


def test_http_200_with_no_valid_records_is_not_working(cfg):
    today = date(2026, 12, 2)
    client, _ = client_for(cfg, lambda p: Resp(200, {"total": 0, "records": []}))
    rep = run_probe(cfg, client, (WHEAT,), today, mirror_session=FakeSession(lambda p: Resp(200, {"data": []})),
                    out=lambda *_: None)
    assert rep["datagov"]["status"] == "NOT_WORKING"
    assert rep["dharun"]["status"] == "NOT_WORKING"


def test_garbage_records_are_not_counted_as_valid(cfg):
    today = date(2026, 12, 2)
    bad = lambda day: make_row(day, lo="0", hi="0", modal="0")  # noqa: E731
    client, _ = client_for(cfg, lambda p: Resp(200, {"total": 1, "records": [bad(day_of(p) or date(2026, 11, 30))]}))
    rep = run_probe(cfg, client, (WHEAT,), today, check_mirror=False, out=lambda *_: None)
    assert rep["datagov"]["status"] == "NOT_WORKING"


def test_probe_reports_status_time_and_counts(cfg):
    today = date(2026, 12, 2)
    client, _ = client_for(cfg, lambda p: Resp(200, {"total": 1, "records": [make_row(day_of(p) or date(2026, 11, 30))]}))
    rep = run_probe(cfg, client, (WHEAT,), today, mirror_session=_mirror_session(today), out=lambda *_: None)
    ep = rep["datagov"]["endpoint_request"]
    assert ep["http"] == 200 and ep["seconds"] is not None and ep["records_returned"] == 1
    assert all(s["http"] == 200 and s["seconds"] is not None for s in rep["datagov"]["samples"])
    chk = rep["dharun"]["checks"]
    assert chk["recent"]["http"] == 200 and chk["recent"]["valid_records"] == 1
    assert chk["60 days ago"]["http"] == 400 and chk["60 days ago"]["error"]


def test_no_key_skips_datagov_but_still_tests_dharun(tmp_path):
    cfg = HistSettings(api_key="", data_dir=tmp_path / "h")
    today = date(2026, 12, 2)
    client, s = client_for(cfg, lambda p: Resp(200, {"records": []}))
    rep = run_probe(cfg, client, (WHEAT,), today, mirror_session=_mirror_session(today), out=lambda *_: None)
    assert rep["datagov"]["status"] == "NOT_TESTED" and s.calls == []
    assert rep["dharun"]["status"] == "WORKING"


# ----------------------------------------------------------------------------- user agent / host check
def test_sessions_created_by_clients_send_a_non_python_user_agent(cfg):
    from app.sources.http import HttpClient
    for session in (HistClient(cfg).session, HttpClient().session):
        assert session.headers["User-Agent"].startswith("curl/")
    assert load_settings(env={"HIST_USER_AGENT": "X/1"}, dotenv_path=cfg.data_dir / "none").user_agent == "X/1"


def test_probe_separates_host_reachable_from_filters_hanging(cfg):
    today = date(2026, 12, 2)

    def handler(p):
        if not any(k.startswith("filters[") for k in p):
            return Resp(200, {"total": 83453087, "records": [make_row(date(2026, 11, 30))]})
        return requests.exceptions.ReadTimeout("slow")
    client, _ = client_for(cfg, handler)
    rep = run_probe(cfg, client, (WHEAT,), today, check_mirror=False, out=lambda *_: None)
    dg = rep["datagov"]
    assert dg["host_check"]["http"] == 200 and dg["status"] == "NOT_WORKING"
    assert dg["reason"].startswith("host answers unfiltered requests")
