"""Each source adapter on its own, for each of the five commodities.

TEST FIXTURES: the payloads below imitate the documented data.gov.in response shape. Their prices
are invented purely to exercise parsing/paging/retry code and are never shown as live data.
Live behaviour is checked with:  python -m scripts.check_sources
"""
import pytest
import requests

from app.commodities import COMMODITY_NAMES
from app.sources.base import ApiError, SourceAuthError, TransientError, normalize_record
from app.sources.datagov import DataGovSource, OFFICIAL_NAMES, build_variety_source
from app.sources.enam import EnamSource
from app.sources.http import HttpClient, redact
from app.sources.legacy import LegacySource
from app.sources.registry import build_sources
from app.services.validation import validate_record
from datetime import date

TODAY = date(2026, 11, 28)
KEY = "TESTKEY123"


class Resp:
    def __init__(self, payload=None, status=200, bad_json=False, headers=None):
        self.payload, self.status_code, self.bad_json, self.headers = payload, status, bad_json, headers or {}

    def json(self):
        if self.bad_json:
            raise ValueError("not json")
        return self.payload


class Session:
    """Scripted session: pops one response (or raises one exception) per GET."""
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def http(script, retries=2):
    sleeps = []
    return HttpClient(session=Session(script), retries=retries, backoff=1.0, sleep=sleeps.append), sleeps


def gov_row(commodity, market="Anta APMC", district="Baran", modal="2852", **over):
    r = {"state": "Rajasthan", "district": district, "market": market, "commodity": commodity,
         "variety": "Other", "grade": "FAQ", "arrival_date": "27/11/2026",
         "min_price": str(int(modal) - 50), "max_price": str(int(modal) + 50), "modal_price": modal}
    r.update(over)
    return r


PRICE = {"Wheat": "2852", "Mustard": "6000", "Bajra": "2700", "Soybean": "5400", "Gram": "5700"}


def page(rows, total=None):
    return Resp({"status": "ok", "total": len(rows) if total is None else total, "count": len(rows),
                 "limit": "500", "offset": "0", "records": rows})


def gov(script, **kw):
    h, sleeps = http(script)
    src = DataGovSource(api_key=KEY, resource_id="RES-1", base_url="https://api.test/resource", http=h, **kw)
    return src, h.session, sleeps


# ------------------------------------------------------------------ data.gov.in, per commodity
@pytest.mark.parametrize("commodity", COMMODITY_NAMES)
def test_datagov_each_commodity_is_requested_and_normalised(commodity):
    official = OFFICIAL_NAMES[commodity][0]
    src, sess, _ = gov([page([gov_row(official, modal=PRICE[commodity])])])
    res = src.fetch("Rajasthan", official)
    call = sess.calls[0]
    assert call["url"] == "https://api.test/resource/RES-1"
    assert call["params"]["api-key"] == KEY and call["params"]["format"] == "json"
    assert call["params"]["filters[state.keyword]"] == "Rajasthan"
    assert call["params"]["filters[commodity]"] == official
    assert call["timeout"] == (10, 30)
    row, reason = validate_record(res.records[0], "Rajasthan", TODAY, expected_commodity=commodity)
    assert reason is None and row["commodity"] == commodity and str(row["price_date"]) == "2026-11-27"
    assert res.requests == 1 and res.failed_requests == 0 and res.pages == 1


def test_datagov_pagination_follows_returned_rows_even_if_server_caps_the_page_size():
    rows = [gov_row("Wheat", market=f"M{i}", modal=str(2800 + i)) for i in range(5)]
    src, sess, _ = gov([page(rows[:2], total=5), page(rows[2:4], total=5), page(rows[4:], total=5)])
    res = src.fetch("Rajasthan", "Wheat")
    assert [c["params"]["offset"] for c in sess.calls] == [0, 2, 4]
    assert len(res.records) == 5 and res.pages == 3


def test_datagov_stops_when_api_ignores_offset():
    same = [gov_row("Wheat", market="M1"), gov_row("Wheat", market="M2")]
    src, sess, _ = gov([page(same, total=99), page(same, total=99)])
    res = src.fetch("Rajasthan", "Wheat")
    assert len(res.records) == 2 and any("ignored offset" in w for w in res.warnings)


def test_datagov_page_cap_is_reported():
    script = [page([gov_row("Wheat", market=f"P{n}")], total=99) for n in range(3)]
    src, _, _ = gov(script, max_pages=3)
    res = src.fetch("Rajasthan", "Wheat")
    assert len(res.records) == 3 and any("stopped after 3 pages" in w for w in res.warnings)


def test_datagov_later_page_failure_keeps_earlier_rows():
    src, _, _ = gov([page([gov_row("Wheat")], total=9), Resp(status=400)])
    res = src.fetch("Rajasthan", "Wheat")
    assert len(res.records) == 1 and any("page 2 failed" in w for w in res.warnings)


def test_datagov_tries_other_filter_styles_and_remembers_the_one_that_works():
    ok = page([gov_row("Wheat")])
    src, sess, _ = gov([Resp(status=400), ok, ok])
    src.fetch("Rajasthan", "Wheat")
    assert "filters[state.keyword]" in sess.calls[0]["params"]
    assert "filters[state]" in sess.calls[1]["params"]
    src.fetch("Rajasthan", "Wheat")
    assert "filters[state]" in sess.calls[2]["params"]            # remembered, no re-probing


def test_datagov_falls_back_to_state_scan_and_picks_the_commodity_locally():
    scan = [gov_row("Bengal Gram(Gram)(Whole)", modal="5700"), gov_row("Wheat"),
            gov_row("Black Gram (Urd Beans)(Whole)", modal="7000"), gov_row("Gram Dal", modal="6500")]
    empty = page([])
    # 3 filter styles all empty, then ONE state-wide read
    src, sess, _ = gov([empty, empty, empty, page(scan)])
    res = src.fetch("Rajasthan", "Gram")
    assert len(res.records) == 1 and res.records[0]["modal_price"] == "5700"
    assert any("state-wide scan" in w for w in res.warnings)
    assert "filters[commodity]" not in sess.calls[-1]["params"]


def test_datagov_state_scan_is_read_once_per_run_and_cleared_by_begin_run():
    scan = [gov_row("Soyabean", modal="5400"), gov_row("Gram", modal="5700")]
    empty = page([])
    src, sess, _ = gov([empty, empty, empty, page(scan), empty, empty, empty])
    assert len(src.fetch("Rajasthan", "Soyabean").records) == 1
    n = len(sess.calls)
    # second commodity: filter attempts hit the (scripted) empty pages, scan comes from cache
    src._style = None
    assert len(src.fetch("Rajasthan", "Gram").records) == 1
    assert len(sess.calls) == n + 3                                # 3 filter styles, no second scan
    src.begin_run()
    assert src._scan is None


def test_datagov_retries_server_errors_with_backoff_and_counts_every_attempt():
    src, sess, sleeps = gov([Resp(status=503), Resp(status=530), page([gov_row("Wheat")])])
    res = src.fetch("Rajasthan", "Wheat")
    assert len(res.records) == 1 and res.requests == 3 and res.failed_requests == 2
    assert sleeps == [1.0, 2.0]                                    # exponential backoff


def test_datagov_honours_retry_after_header():
    src, _, sleeps = gov([Resp(status=429, headers={"Retry-After": "7"}), page([gov_row("Wheat")])])
    src.fetch("Rajasthan", "Wheat")
    assert sleeps == [7.0]


def test_datagov_timeouts_exhaust_retries_then_raise_transient():
    src, sess, sleeps = gov([requests.exceptions.ReadTimeout("slow")] * 3)
    with pytest.raises(TransientError, match="timed out"):
        src.fetch("Rajasthan", "Wheat")
    assert len(sess.calls) == 3 and len(sleeps) == 2               # 1 try + 2 retries, no style probing
    assert src.http.failed_requests == 3


def test_datagov_rejected_key_fails_immediately_without_retrying():
    src, sess, _ = gov([Resp(status=403)])
    with pytest.raises(SourceAuthError):
        src.fetch("Rajasthan", "Wheat")
    assert len(sess.calls) == 1


def test_datagov_non_json_body_is_a_failed_attempt():
    src, _, _ = gov([Resp(bad_json=True)] * 3)
    with pytest.raises(TransientError, match="not valid JSON"):
        src.fetch("Rajasthan", "Wheat")


def test_datagov_error_payload_and_wrong_shape_are_api_errors():
    src, _, _ = gov([Resp({"status": "error", "message": "bad filter"})] * 3)
    with pytest.raises(ApiError, match="bad filter"):
        src.fetch("Rajasthan", "Wheat")
    src, _, _ = gov([Resp({"unexpected": 1})] * 3)
    with pytest.raises(ApiError, match="unexpected response shape"):
        src.fetch("Rajasthan", "Wheat")


def test_api_key_never_appears_in_error_text():
    url = "https://api.data.gov.in/resource/x?api-key=SECRETVALUE&format=json"
    assert "SECRETVALUE" not in redact(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
    src, _, _ = gov([requests.exceptions.ConnectionError(f"failed for {url}")] * 3)
    with pytest.raises(TransientError) as e:
        src.fetch("Rajasthan", "Wheat")
    assert "SECRETVALUE" not in str(e.value)


def test_datagov_configuration_states():
    assert DataGovSource(api_key="", resource_id="R").configured()[0] is False
    ok, why = DataGovSource(api_key="", resource_id="R").configured()
    assert "DATA_GOV_API_KEY" in why
    assert DataGovSource(api_key="k", resource_id="").configured()[0] is False
    assert DataGovSource(api_key="k", resource_id="R", enabled=False).configured() == (False, "disabled in settings")
    assert DataGovSource(api_key="k", resource_id="R").configured() == (True, "")


# ------------------------------------------------------------------ variety-wise dataset
def test_variety_source_handles_capitalised_agmarknet_field_names():
    raw = {"State": "Rajasthan", "District": "Kota", "Market": "Kota APMC", "Commodity": "Soyabean",
           "Variety": "Yellow", "Grade": "FAQ", "Arrival_Date": "27/11/2026",
           "Min_x0020_Price": "5300", "Max_x0020_Price": "5700", "Modal_x0020_Price": "5500"}
    h, _ = http([page([raw])])
    src = build_variety_source(http=h)
    src.api_key = KEY
    res = src.fetch("Rajasthan", "Soyabean")
    row, reason = validate_record(res.records[0], "Rajasthan", TODAY, expected_commodity="Soybean")
    assert reason is None and float(row["modal_price"]) == 5500 and row["variety"] == "Yellow"
    assert src.name == "datagov_variety" and src.priority == 1 and src.role == "additional"


@pytest.mark.parametrize("commodity", COMMODITY_NAMES)
def test_variety_source_each_commodity(commodity):
    name = OFFICIAL_NAMES[commodity][0]
    h, _ = http([page([gov_row(name, modal=PRICE[commodity], variety="Dara")])])
    src = build_variety_source(http=h)
    src.api_key = KEY
    res = src.fetch("Rajasthan", name)
    row, reason = validate_record(res.records[0], "Rajasthan", TODAY, expected_commodity=commodity)
    assert reason is None and row["variety"] == "Dara"


# ------------------------------------------------------------------ normalisation
def test_normalize_record_maps_known_spellings_and_invents_nothing():
    out = normalize_record({"Arrival_Date": "1/1/2026", "Min_x0020_Price": "1", "STATE": "Rajasthan"})
    assert out == {"date": "1/1/2026", "min_price": "1", "state": "Rajasthan"}
    assert "modal_price" not in out                    # absent stays absent, never 0
    assert normalize_record("junk") == "junk"


# ------------------------------------------------------------------ legacy + e-NAM + registry
class LegacyClient:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def fetch(self, state, commodity):
        self.calls.append((state, commodity))
        if self.error:
            raise self.error
        return self.result


@pytest.mark.parametrize("commodity", COMMODITY_NAMES)
def test_legacy_source_each_commodity(commodity):
    from app.services.api_client import FetchResult
    rec = {"date": "2026-11-27", "state": "Rajasthan", "district": "Baran", "market": "Anta APMC",
           "commodity": commodity, "variety": "Other", "grade": "FAQ", "min_price": 1500,
           "max_price": 6500, "modal_price": int(PRICE[commodity])}
    client = LegacyClient(FetchResult(records=[rec]))
    res = LegacySource(client=client, enabled=True).fetch("Rajasthan", commodity)
    assert client.calls == [("Rajasthan", commodity)] and len(res.records) == 1 and res.requests == 1


def test_legacy_source_propagates_failures_and_counts_them():
    src = LegacySource(client=LegacyClient(error=ApiError("boom")), enabled=True)
    with pytest.raises(ApiError):
        src.fetch("Rajasthan", "Wheat")
    assert LegacySource(client=LegacyClient(), enabled=False).configured()[0] is False


def test_enam_is_off_by_default_and_honest_about_why():
    src = EnamSource(enabled=False)
    ok, why = src.configured()
    assert ok is False and "no documented public price API" in why
    assert EnamSource(enabled=True, data_url="").configured() == (False, "ENAM_DATA_URL is not set")
    assert EnamSource(enabled=True, data_url="https://x/y").configured() == (True, "")
    assert EnamSource(enabled=False).role == "verification"


@pytest.mark.parametrize("commodity", COMMODITY_NAMES)
def test_enam_each_commodity_list_and_wrapped_payloads(commodity):
    row = gov_row(commodity, modal=PRICE[commodity])
    for payload in ([row], {"data": [row]}):
        h, _ = http([Resp(payload)])
        res = EnamSource(http=h, enabled=True, data_url="https://enam.test/api").fetch("Rajasthan", commodity)
        assert len(res.records) == 1 and res.records[0]["commodity"] == commodity


def test_enam_unexpected_shape_and_probe():
    h, _ = http([Resp({"nope": 1})])
    with pytest.raises(ApiError):
        EnamSource(http=h, enabled=True, data_url="https://enam.test/api").fetch("Rajasthan", "Wheat")
    h, _ = http([Resp(status=200)])
    assert EnamSource(http=h).probe() == (True, "HTTP 200")
    h, _ = http([requests.exceptions.ConnectionError("down")])
    ok, detail = EnamSource(http=h).probe()
    assert ok is False and "not reachable" in detail
    h, _ = http([Resp(status=530)])
    assert EnamSource(http=h).probe()[0] is False


def test_registry_order_roles_and_test_override():
    names = [(s.name, s.role, s.priority) for s in build_sources()]
    assert names == [("datagov", "primary", 0), ("datagov_variety", "additional", 1),
                     ("legacy", "additional", 2), ("enam", "verification", 90)]
    only = build_sources(client=LegacyClient())
    assert [s.name for s in only] == ["legacy"]


def test_legacy_network_failures_are_transient_but_shape_errors_are_not():
    down = LegacySource(client=LegacyClient(error=ApiError("request failed: 530 Server Error")), enabled=True)
    with pytest.raises(TransientError):
        down.fetch("Rajasthan", "Wheat")
    odd = LegacySource(client=LegacyClient(error=ApiError("unexpected response shape (top-level: ['x'])")), enabled=True)
    with pytest.raises(ApiError) as e:
        odd.fetch("Rajasthan", "Wheat")
    assert not isinstance(e.value, TransientError)
