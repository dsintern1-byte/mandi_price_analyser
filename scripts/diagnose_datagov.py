"""Find out WHY data.gov.in times out: one small request per filter combination, each with its own
status, time and record count. Cases 3-7 use the curl-style User-Agent that case 2 showed works. Prints no API key. Usage: python -m scripts.diagnose_datagov"""
from __future__ import annotations

import time
from datetime import date, timedelta

import requests

from app.historical.client import redact
from app.historical.settings import load_settings

TIMEOUT = 25


def main() -> int:
    cfg = load_settings()
    if not cfg.api_key:
        print("DATA_GOV_API_KEY is not set in .env")
        return 2
    url = f"{cfg.base_url.rstrip('/')}/{cfg.resource_id}"
    yesterday = (date.today() - timedelta(days=1)).strftime("%d/%m/%Y")
    base = {"api-key": cfg.api_key, "format": "json", "offset": 0, "limit": 1}
    curl = {"User-Agent": "curl/8.4.0", "Accept": "*/*"}
    cases = [
        ("1 no filters, default python UA", {}, None),
        ("2 no filters, curl-like UA", {}, {"User-Agent": "curl/8.4.0", "Accept": "*/*"}),
        ("3 filters[State]", {"filters[State]": cfg.state}, curl),
        ("4 filters[state.keyword]", {"filters[state.keyword]": cfg.state}, curl),
        ("5 filters[Commodity]=Wheat", {"filters[Commodity]": "Wheat"}, curl),
        ("6 State + Commodity", {"filters[State]": cfg.state, "filters[Commodity]": "Wheat"}, curl),
        ("7 State + Commodity + Arrival_Date", {"filters[State]": cfg.state, "filters[Commodity]": "Wheat",
                                                "filters[Arrival_Date]": yesterday}, curl),
    ]
    print(f"{url}\n")
    for label, extra, headers in cases:
        started = time.monotonic()
        try:
            r = requests.get(url, params={**base, **extra}, headers=headers, timeout=TIMEOUT)
            secs = time.monotonic() - started
            try:
                body = r.json()
                recs = body.get("records")
                info = f"records={len(recs) if isinstance(recs, list) else 'n/a'} total={body.get('total')}"
            except ValueError:
                info = "body not JSON"
            print(f"{label:<40} HTTP {r.status_code} in {secs:5.1f}s  {info}")
        except requests.exceptions.Timeout:
            print(f"{label:<40} TIMED OUT after {TIMEOUT}s")
        except requests.exceptions.RequestException as exc:
            print(f"{label:<40} FAILED {redact(exc)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
