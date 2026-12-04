# Rajasthan Mandi Price Analysis Dashboard

A data-driven web application for tracking, analyzing, and comparing daily Wheat, Mustard, Bajra, Soybean and Gram (Chana) mandi prices across Rajasthan, India.

The platform collects mandi price data through an API, stores historical records in MySQL, and presents interactive market insights through a web dashboard.

## Project Overview

The Rajasthan Mandi Price Analysis Dashboard helps users understand agricultural market trends through daily price monitoring, market comparisons, historical analysis, and automated data collection.

### Key Features

- **Automated Data Collection:** Fetches Rajasthan Wheat, Mustard, Bajra, Soybean and Gram mandi prices (Rajasthan only; other states are rejected).
- **MySQL Database:** Stores historical mandi price records.
- **Duplicate Prevention:** Prevents duplicate price entries.
- **Automatic Refresh:** Scheduled data collection every 3 hours.
- **Manual Refresh:** Allows users to trigger data collection.
- **Interactive Dashboard:** Displays market insights and price analytics.
- **Price Trend Analysis:** Tracks changes in modal, minimum, and maximum prices.
- **Market Comparison:** Compares prices across different mandis.
- **Dynamic Filters:** Filter data by commodity, district, market, and date.
- **CSV Export:** Download filtered mandi price records.
- **Data Freshness Monitoring:** Displays the latest update time and API status.

## Technology Stack

| Component | Technology |
|---|---|
| Backend | Python, FastAPI |
| Frontend | HTML, CSS, JavaScript |
| Charts | Chart.js |
| Database | MySQL |
| ORM | SQLAlchemy |
| Data Processing | Pandas |
| API Integration | Requests |
| Scheduler | APScheduler |
| Testing | Pytest |

## Data Source

Mandi price data is retrieved through:

`https://api.dharun.dev/v1/mandi`

The provider attributes the underlying data to Agmarknet, published through India's data.gov.in platform.

**Scope:** Rajasthan  
**Commodities:** Wheat, Mustard, Bajra, Soybean, Gram (Chana, whole)  
**Price Unit:** Indian Rupees per quintal (100 kg)

Data availability and freshness depend on the API provider.

## Project Architecture

```
mandi_price_dashboard/
├── app/
│   ├── main.py            # FastAPI app, health checks, middleware, serves the frontend
│   ├── config.py, database.py, models.py, scheduler.py
│   ├── routes/dashboard.py     # /api/filters, kpis, trends, markets/compare, prices, export/csv, freshness
│   └── services/               # api_client, ingest, validation, analytics, queries
├── frontend/                   # plain HTML + CSS + vanilla JS + Chart.js (no build step)
│   ├── index.html, favicon.svg
│   ├── css/style.css
│   ├── js/ utils.js, api.js, charts.js, panels.js, app.js
│   └── vendor/chart.umd.js     # Chart.js 4.4.7, vendored (works offline)
├── scripts/ init_db.py, import_csv.py, run_dev.ps1, run_prod.ps1
├── sql/schema.sql
└── tests/
```

## Installation and Setup

### 1. Clone the repository

```bash
git clone https://github.com/YOUR_USERNAME/YOUR_REPOSITORY.git
cd data_finding
```

### 2. Create a virtual environment

```powershell
python -m venv venv
venv\Scripts\activate
```

### 3. Install dependencies

```powershell
pip install -r requirements.txt
```

### 4. Configure MySQL

Create the database:

```sql
CREATE DATABASE rajasthan_mandi;
```

### 5. Configure environment variables

Create a `.env` file in the project root.

Example:

```env
DATABASE_URL=mysql+pymysql://YOUR_USERNAME:YOUR_PASSWORD@localhost:3306/rajasthan_mandi
```

Use your actual database credentials locally. Never commit `.env` to GitHub.

### 6. Start the server (API + dashboard together)

```powershell
.\scripts\run_dev.ps1
```

or, without the helper script:

```powershell
python -m uvicorn app.main:app --reload --port 8000
```

Backend URL:

`http://localhost:8000`

API documentation:

`http://localhost:8000/docs`

### 7. Open the dashboard

The dashboard is served by FastAPI itself (no Node/Vite needed). Open:

`http://localhost:8000`



## Dashboard Analytics

The dashboard is designed to provide:

- Average modal price
- Lowest minimum price
- Highest maximum price
- Reporting market count
- Price percentage change
- Historical price trends
- Market-wise and district-wise comparisons
- Filtered mandi price records
- Commodity-wise comparison (latest prices, history in ₹ or rebased index)
- District-wise analysis for one commodity, and a district × commodity matrix
- MSP comparison: price vs Minimum Support Price per commodity, and which markets/districts are below it
- CSV reports: commodity summary, district analysis, MSP comparison, price history

Commodities with no data are shown as "no data" (never zero or guessed), and an MSP is shown only when one
is on record for the price date.

## Data sources (multi-source collection)

| Priority | Source | Role | Needs |
|---|---|---|---|
| 0 | data.gov.in "Current daily price of various commodities from various markets (Mandi)" | Primary | free `DATA_GOV_API_KEY` |
| 1 | data.gov.in variety-wise daily market prices | Additional | same key; resource id is configurable and unverified |
| 2 | Original mirror API (`api.dharun.dev`) | Additional (legacy) | nothing |
| 90 | e-NAM | Verification only, never writes prices | a JSON endpoint you may use (`ENAM_DATA_URL`) |
| – | Stored history in MySQL | Fallback | nothing: existing rows are never deleted |

How a refresh works: for each of the five commodities the sources are tried in priority order. If one
fails or has nothing, the next is used automatically (set `MERGE_ALL_SOURCES=true` to collect from all).
All sources share the same HTTP rules: connect/read timeouts, retries with exponential backoff
(`Retry-After` honoured), pagination that follows the rows actually returned, and a per-run circuit
breaker so a dead source is skipped after `SOURCE_TRIP_AFTER` failures in a row. API keys are redacted
from every log, database row and dashboard message.

Data rules: Rajasthan only; five commodities only; a missing price is stored as missing (NULL), never 0,
and never replaces a stored price; records are never deleted; the same market/day/variety/grade is one
record no matter how many sources report it (`record_sources` remembers who reported it). If two sources
disagree, the lower priority number wins and the disagreement is counted as a conflict. Rows saved before
this upgrade have no source tag and are shown as "from before source tracking".

The **Data sources & freshness** panel (`GET /api/sources`) shows each source's status, last successful
fetch, failed requests in the last 24 h, latest price date, per-commodity coverage, the e-NAM
cross-check, and whether the dashboard is currently serving stored history.

**Test every source and commodity against the real services** (nothing is written without `--store`):

```bash
python -m scripts.check_sources                    # all sources x all five commodities
python -m scripts.check_sources --source datagov   # one source
python -m scripts.check_sources --commodity Gram   # one commodity
```

## MSP (Minimum Support Price)

MSP is stored in the `msp_rates` table (created and seeded automatically on startup, or with
`python -m scripts.init_db`). A price is compared with the MSP of the marketing season its date falls in:
rabi crops (Wheat, Mustard, Gram) 1 Apr–31 Mar, kharif crops (Bajra, Soybean) 1 Oct–30 Sep.
Built-in values: RMS 2024-25 to 2027-28 (rabi) and KMS 2025-26, 2026-27 (kharif; Bajra = hybrid, Soybean = yellow).
When a new MSP is announced, add one row, no code change:

```sql
INSERT INTO msp_rates (commodity, season, applies_from, applies_to, msp, source)
VALUES ('Bajra', 'KMS 2027-28', '2027-10-01', '2028-09-30', 0 /* announced value */, 'CCEA approval, <date>');
```

Rows in the table override the built-in values for the same commodity and season. MSP applies to government
procurement; mandi prices are shown against it for reference.

## Data accuracy rules

- Rajasthan only; rows for other states are rejected.
- A row must belong to the commodity that was requested (Gram never receives Gram Dal, Black Gram or Wheat rows).
- API spellings ("Soyabean", "Bajra(Pearl Millet/Cumbu)", "Bengal Gram(Gram)(Whole)") are stored under one canonical name.
- Prices outside a wide plausible range per commodity (possible ₹/kg or ₹/ton unit errors) are rejected.
- Duplicates are prevented by a unique hash of date, state, district, market, commodity, variety and grade.
- A commodity the API has nothing for is noted in the refresh log without failing the refresh; an API error makes it "partial".

## API Endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /` | The dashboard |
| `GET /docs` | Interactive API docs (disable with `DOCS_ENABLED=false`) |
| `GET /health` | Full status: database, scheduler, data freshness, version, uptime |
| `GET /health/live` | Liveness probe (never touches MySQL) |
| `GET /health/ready` | Readiness probe (503 if MySQL or scheduler is down) |
| `GET /api/filters`, `/api/kpis`, `/api/trends`, `/api/markets/compare` | Dashboard analytics (KPIs and trends now include MSP) |
| `GET /api/commodities` | The five commodities with data availability |
| `GET /api/compare/commodities`, `/api/compare/trends` | Cross-commodity comparison and history (ignore the `commodity` filter) |
| `GET /api/districts/analysis` (needs `commodity`), `/api/districts/matrix` | District-wise analysis |
| `GET /api/msp`, `/api/msp/breakdown` (needs `commodity`) | MSP comparison |
| `GET /api/export/report?kind=commodity_summary\|district_analysis\|msp\|history` | CSV reports |
| `GET /api/prices` | Sortable, paginated price records |
| `GET /api/export/csv` | CSV export of the current filters |
| `GET /api/freshness`, `/api/refresh/status`, `/api/fetch-logs` | Data freshness and refresh history |
| `POST /api/refresh` | Manual refresh (409 if one is running, 429 during the cooldown) |
| `POST /api/history/backfill?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD` | Insert-only historical backfill from the legacy mirror (rolling 30-day window) |
| `GET /api/weekly/summary` | Current 7-calendar-day vs preceding 7-calendar-day commodity movement and coverage |
| `GET /api/weekly/report.pdf` | Download the landscape Weekly Market Report PDF |

## Testing

Run the test suite:

```powershell
python -m pytest tests -v
```

Tests that need no database server run against in-memory SQLite (see `tests/conftest.py`).

## Future Enhancements

- Machine learning-based mandi price forecasting
- Seasonal price trend analysis
- Commodity demand and supply analysis
- Market-wise price alerts
- District-level agricultural insights
- Advanced statistical reporting
- Cloud deployment and production monitoring

## Project Objective

The objective is to build a reliable agricultural market analytics platform that transforms mandi price data into meaningful insights and supports better data-driven decision
---

## React dashboard frontend (redesigned)

The project now includes a polished React + Vite dashboard in `frontend/src`. It uses the existing FastAPI endpoints and database; no backend rewrite or new API routes are required.

### Development

Run the FastAPI backend in one terminal using the existing project instructions. In another terminal:

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. Vite proxies `/api` and `/health` requests to `http://127.0.0.1:8000`.

### Production / serve React through FastAPI

```bash
cd frontend
npm install
npm run build
```

Then start FastAPI using the existing command. FastAPI serves the compiled React app from `frontend/dist` at `/` and its fingerprinted assets from `/assets`. If `frontend/dist` does not exist, the original static frontend remains the fallback.

### API configuration

For same-origin production hosting, leave `VITE_API_BASE_URL` empty. For a separately hosted frontend, set `VITE_API_BASE_URL` in `frontend/.env` to the FastAPI origin, for example `https://your-api.example.com`, and configure the backend CORS allowlist for the frontend origin.

### Frontend sections

- Overview and latest price records
- Price analysis and historical trends
- Five-commodity comparison and MSP position
- Mandi and district comparison
- District analysis and district × commodity coverage matrix
- Multi-commodity price/index trends
- Source health, refresh status and collection logs
- CSV report downloads

All dashboard data is loaded from the existing `/api/*` endpoints. The UI does not substitute invented market prices for unavailable backend data.


## Historical backfill and weekly reporting

The primary data.gov.in resource configured above is a **current daily** mandi-price feed. It is not treated as a guaranteed historical range API. The configured legacy mirror (`api.dharun.dev`) documents a `date=YYYY-MM-DD` query for individual dates within its rolling **last 30 days**. MandiLens therefore backfills history from that mirror one date and commodity at a time; it does not invent records and it cannot retrieve dates older than the provider's retention window. Existing rows are insert-only during this backfill: a duplicate record hash is counted as already stored and its saved prices are not changed.

Use the Reports page's **Backfill last 14 days** action, or call the API directly:

```powershell
curl -X POST "http://127.0.0.1:8000/api/history/backfill?date_from=2026-11-18&date_to=2026-12-01"
```

The endpoint accepts an inclusive date range no older than 30 days and no later than today. It queries the configured mirror, validates each response against the requested date, Rajasthan, and the requested commodity, records per-source collection logs, and continues after individual request failures. For a complete weekly comparison, collect at least 14 consecutive calendar days. The weekly report anchors its current seven-day window to the latest stored date in the selected scope and compares it with the immediately preceding seven calendar days. Missing period averages are labelled as insufficient data; no dates are filled or interpolated.

`reportlab` is required for PDF generation and is included in `requirements.txt`. The PDF embeds the bundled DejaVu Sans font so the rupee symbol renders consistently.


## Historical data collection (CSV only)

Separate from the live refresh and the MySQL database: **nothing here reads or writes SQL**, and the
dashboard, `/api/*` endpoints and live scheduler are untouched. Code: `app/historical/`, CLI:
`scripts/historical_data.py`, tests: `tests/test_historical.py`.

### Which source can supply 2024-2026?

| Source | Verdict |
|---|---|
| `api.dharun.dev/v1/mandi` | **Not usable for history.** Its docs state `date` must be within the last 30 days and only 30 days are kept. `probe` re-checks this with real requests. |
| data.gov.in "Variety-wise Daily Market Prices Data of Commodity" (`35985678-0d79-46b4-9ed6-6f13308a1d24`) | The resource other projects report multi-year history from, filterable per day with `Arrival_Date`. **Must be verified from your machine with `probe`**; it is reported to refuse non-Indian IPs. |

Needs `DATA_GOV_API_KEY` in `.env` (the same free key the live pipeline uses).

### Workflow

```powershell
python -m scripts.historical_data probe        # 1. proves what the API really returns for 2024/2025/2026
python -m scripts.historical_data collect      # 2. Wheat, Bajra, Maize, Mustard, Soybean, Gram, Rajasthan, 2024-01-01 .. today
python -m scripts.historical_data status       # 3. rows, dates, gaps, failed days
python -m scripts.historical_data prepare-ml   # 4. validate + build ML / report datasets
python -m scripts.historical_data retention plan     # 5. preview deletions (deletes nothing)
```

`collect` options: `--from/--to YYYY-MM-DD`, `--commodity Maize` (repeatable), `--force`.
All settings are `HIST_*` environment variables (see `app/historical/settings.py`), e.g.
`HIST_START_DATE`, `HIST_REQUEST_DELAY`, `HIST_RETRIES`, `HIST_BASE_URL`, `HIST_DATA_DIR`.

### How it behaves

- **Date filtering:** one request per (date, commodity) using `filters[Arrival_Date]`; every returned row must
  carry that date, state and commodity or it is rejected. If the API ignores the date filter the run aborts.
- **Pagination:** follows rows actually returned and the reported `total`; a day that cannot be read in full is
  marked failed, never stored half-read.
- **Retries/errors:** exponential backoff (honours `Retry-After`) for timeouts, 429, 5xx; 401/403 abort at once;
  the run stops after `HIST_MAX_CONSECUTIVE_FAILURES` failures in a row; API keys are redacted everywhere.
- **Resumable:** `data/historical/state/checkpoint.csv` remembers finished days; re-runs skip them and retry failures.
- **Storage:** `data/historical/prices/<commodity>_<year>.csv`. Duplicate key = date + state + district + market +
  commodity + variety + grade. Existing rows are never changed; a same-key row with different prices is kept as
  stored and logged in `quality/conflicts.csv`. Rejected rows and their reasons go to `quality/rejected.csv`.
- **Honest verdicts:** `COMPLETE` needs real stored rows and zero failed days; otherwise `PARTIAL`, `ABORTED` or `NO DATA`.

### Validation and ML preparation

Stage 1 (before storing): Rajasthan only, requested commodity only, parseable date, positive numeric
min/max/modal prices inside a plausible Rs/quintal range (catches Rs/kg and Rs/tonne mistakes).
Stage 2 (`prepare-ml`): min <= modal <= max, no duplicate keys, outliers (modal beyond 1.5x its commodity-month
median, groups of 5+) flagged and excluded from training but kept in the raw CSVs. Outputs in `data/historical/ml/`:
`training_dataset.csv`, `daily_commodity_summary.csv`, `flagged_outliers.csv`, `rejected_for_ml.csv`,
`quality_report.md/.json`. Each commodity is `READY` only with enough rows and distinct dates
(`HIST_ML_MIN_ROWS`, `HIST_ML_MIN_DAYS`). Nothing is filled or interpolated.

### Retention policy (never deletes without your confirmation)

- Deletion can only be applied on/after `HIST_RETENTION_DELETE_AFTER` (default `12-26`, i.e. 26 December).
- Eligible rows: dated before `today - HIST_RETENTION_KEEP_DAYS` (default 730 = a rolling 2 years).
- `retention plan` lists exactly what is eligible and prints a token tied to the current files and cutoff.
- `retention apply` needs you to type `DELETE <token>` (or pass `--token`); it refuses in non-interactive runs
  without a token, and refuses if the files changed since the plan. A backup is copied to
  `data/historical/_retention_backup/` first (`HIST_RETENTION_BACKUP=false` disables it).
- Collection and `prepare-ml` never delete. Re-run `prepare-ml` after a deletion.


### Probe output and dependency pins

`python -m scripts.historical_data probe` tests data.gov.in and the Dharun mirror independently (`--only datagov` / `--only dharun` to run one). It prints real HTTP status, response time, errors and record counts, and marks a source `WORKING` only when it returned valid mandi price records. Dharun keeps only the last 30 days, so it is reported as a live feed and never used for history. `requirements.txt` pins `chardet<6` with `urllib3`/`charset-normalizer` ranges to avoid `RequestsDependencyWarning` with `requests==2.32.3`.

### data.gov.in and the User-Agent

data.gov.in does not answer requests sent with the default `python-requests` User-Agent (they hang until the timeout), while the same request with a curl-style agent returns in about a second. Both the historical client and the live data.gov.in sources now send `curl/8.4.0`. Override with `HIST_USER_AGENT` (historical) or `SOURCE_USER_AGENT` (live sources) in `.env`. `python -m scripts.diagnose_datagov` tests each filter combination separately.


### Forecasting (train on history, test on held-out data)

```
pip install -r requirements.txt
python -m scripts.historical_data prepare-ml
python -m scripts.forecast backtest        # train before 2026-12-01, test on the rest; writes ml/forecast_report.md
python -m scripts.forecast train-final     # after the backtest: train on ALL data
python -m scripts.forecast predict         # ~7-day-ahead forecast per market -> ml/forecasts_latest.csv
```

The model predicts the change from each market's latest price, and is always compared with "price stays the same". Samples are split by target date and features only use past reports (`tests/test_forecast.py` proves both).

#### Walk-forward backtest (is the model going stale? which crops are proven?)

```powershell
python -m scripts.forecast walkforward                                   # monthly folds from 2025-07-01 (a few minutes)
python -m scripts.forecast walkforward --first-test 2026-01-01 --step-months 2   # faster
```

For each month, a model is trained only on data known before that month and used for forecasts issued in it;
a second model trained once and never refreshed is scored on the same forecasts. "Better"/"worse" than
"price stays the same" is declared only when the 95% bootstrap interval (resampling calendar weeks) excludes
zero. A crop is marked SUPPORTED only if it is better in that sense and beat the baseline in at least 60% of
months. Output: `ml/walkforward_report.md`, `.json`, `walkforward_predictions.csv`. Tests: `tests/test_walkforward.py`
(including a leakage check and a check that real, learnable patterns are detected while random walks never
come out "better").

#### Publishing: proven crops only, calibrated price ranges

```powershell
python -m scripts.forecast walkforward          # refresh the evidence (monthly)
python -m scripts.forecast train-final          # retrain on all data (retraining measurably helps)
python -m scripts.forecast predict --publish    # -> ml/forecasts_publish.csv
```

- `--supported-only` keeps only crops the last walk-forward run marked SUPPORTED; it refuses to run if that report
  is missing, older than 45 days behind the data, or for a different horizon.
- `--calibrated-ranges` adds `range_low_80` / `range_high_80`: a split-conformal correction (per crop) computed from the
  realised out-of-sample forecasts of the last ~6 months. The walk-forward report shows the coverage this actually
  achieved month by month. Use the range only where `range_status` is `calibrated (80%)`; the older
  `likely_low_p10` / `likely_high_p90` columns are not calibrated.
- `forecasts_latest.csv` (all crops, internal) is never changed by publishing. Tests: `tests/test_calibration.py`.
