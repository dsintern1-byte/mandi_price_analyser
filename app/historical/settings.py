"""Settings for historical collection, read from environment variables / the project .env.

Only the standard library is used so this module works without the database stack.
The data.gov.in key is shared with the live pipeline (DATA_GOV_API_KEY); everything else is
HIST_* and has a safe default.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class ConfigError(ValueError):
    """A setting has a value that cannot be used."""


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        values[key.strip()] = val
    return values


def _parse_date(name: str, text: str) -> date:
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ConfigError(f"{name} must be YYYY-MM-DD, got {text!r}") from exc


def _num(name: str, text: str, cast):
    try:
        return cast(text)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {text!r}") from exc


def _flag(text: str) -> bool:
    return text.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class HistSettings:
    # --- source -------------------------------------------------------------------------
    api_key: str = ""
    base_url: str = "https://api.data.gov.in/resource"
    # data.gov.in "Variety-wise Daily Market Prices Data of Commodity" (Agmarknet). This is the
    # resource other projects report multi-year history from. The probe command verifies it.
    resource_id: str = "35985678-0d79-46b4-9ed6-6f13308a1d24"
    state: str = "Rajasthan"
    # data.gov.in hangs (no response at all) for requests sent with the default "python-requests"
    # User-Agent, while the same request with a curl-style agent answers in ~1s (verified by
    # scripts/diagnose_datagov.py). Override with HIST_USER_AGENT if the host changes its mind.
    user_agent: str = "curl/8.4.0"
    # The original live mirror. Only used by `probe` to show its date limit; never for history.
    mirror_url: str = "https://api.dharun.dev/v1/mandi"
    commodities: tuple[str, ...] = ("Wheat", "Bajra", "Maize", "Mustard", "Soybean", "Gram")

    # --- window -------------------------------------------------------------------------
    start_date: date = date(2024, 1, 1)
    end_date: date | None = None            # None = today

    # --- HTTP ---------------------------------------------------------------------------
    page_size: int = 1000                   # the server may cap this; paging follows rows returned
    max_pages: int = 50                     # per (day, commodity); a safety net, not an expectation
    retries: int = 4                        # extra attempts after the first
    backoff_seconds: float = 2.0            # 2s, 4s, 8s, 16s ... (Retry-After honoured)
    connect_timeout: int = 10
    read_timeout: int = 60
    request_delay: float = 0.4              # polite pause between requests
    max_consecutive_failures: int = 12      # stop instead of hammering a dead/blocked host

    # --- storage ------------------------------------------------------------------------
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "historical")

    # --- validation / ML ----------------------------------------------------------------
    outlier_ratio: float = 1.5              # flag modal price >1.5x or <1/1.5 of its commodity-month median
    outlier_min_group: int = 5              # don't judge outliers in groups smaller than this
    ml_min_rows: int = 500                  # per commodity, before it is called ML-ready
    ml_min_days: int = 120                  # per commodity: distinct dates with data

    # --- retention (nothing is ever deleted without explicit confirmation) ----------------
    retention_delete_after: str = "12-26"   # MM-DD: deletion is only allowed on/after this date each year
    retention_keep_days: int = 730          # rows older than (today - this) are "eligible"
    retention_backup: bool = True           # copy touched files to _retention_backup/ first

    # ----------------------------------------------------------------------------------
    @property
    def prices_dir(self) -> Path:
        return self.data_dir / "prices"

    @property
    def ml_dir(self) -> Path:
        return self.data_dir / "ml"

    @property
    def quality_dir(self) -> Path:
        return self.data_dir / "quality"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "_retention_backup"

    def effective_end(self, today: date | None = None) -> date:
        return self.end_date or (today or date.today())

    def retention_trigger(self, today: date) -> date:
        """The date this year on/after which deletion may be applied (MM-DD setting)."""
        try:
            month, day = (int(p) for p in self.retention_delete_after.split("-"))
            return date(today.year, month, day)
        except ValueError as exc:
            raise ConfigError(f"HIST_RETENTION_DELETE_AFTER must be MM-DD, got {self.retention_delete_after!r}") from exc


def load_settings(env: dict[str, str] | None = None, dotenv_path: Path | None = None) -> HistSettings:
    """Build settings. Real environment variables win over the .env file."""
    merged = dict(_load_dotenv(dotenv_path if dotenv_path is not None else BASE_DIR / ".env"))
    merged.update(os.environ if env is None else env)
    get = lambda k, d=None: merged.get(k, d)  # noqa: E731
    base = HistSettings()
    kw: dict = {}

    if get("DATA_GOV_API_KEY"):
        kw["api_key"] = get("DATA_GOV_API_KEY").strip()
    for env_name, attr in (("HIST_BASE_URL", "base_url"), ("HIST_RESOURCE_ID", "resource_id"), ("HIST_USER_AGENT", "user_agent"),
                           ("HIST_STATE", "state"), ("MANDI_API_URL", "mirror_url"), ("HIST_RETENTION_DELETE_AFTER", "retention_delete_after")):
        if get(env_name):
            kw[attr] = get(env_name).strip()
    if get("HIST_COMMODITIES"):
        kw["commodities"] = tuple(c.strip() for c in get("HIST_COMMODITIES").split(",") if c.strip())
    if get("HIST_START_DATE"):
        kw["start_date"] = _parse_date("HIST_START_DATE", get("HIST_START_DATE"))
    if get("HIST_END_DATE"):
        kw["end_date"] = _parse_date("HIST_END_DATE", get("HIST_END_DATE"))
    for env_name, attr, cast in (
        ("HIST_PAGE_SIZE", "page_size", int), ("HIST_MAX_PAGES", "max_pages", int),
        ("HIST_RETRIES", "retries", int), ("HIST_BACKOFF_SECONDS", "backoff_seconds", float),
        ("HIST_CONNECT_TIMEOUT", "connect_timeout", int), ("HIST_READ_TIMEOUT", "read_timeout", int),
        ("HIST_REQUEST_DELAY", "request_delay", float),
        ("HIST_MAX_CONSECUTIVE_FAILURES", "max_consecutive_failures", int),
        ("HIST_OUTLIER_RATIO", "outlier_ratio", float), ("HIST_OUTLIER_MIN_GROUP", "outlier_min_group", int),
        ("HIST_ML_MIN_ROWS", "ml_min_rows", int), ("HIST_ML_MIN_DAYS", "ml_min_days", int),
        ("HIST_RETENTION_KEEP_DAYS", "retention_keep_days", int),
    ):
        if get(env_name):
            kw[attr] = _num(env_name, get(env_name), cast)
    if get("HIST_RETENTION_BACKUP") is not None:
        kw["retention_backup"] = _flag(get("HIST_RETENTION_BACKUP"))
    if get("HIST_DATA_DIR"):
        path = Path(get("HIST_DATA_DIR"))
        kw["data_dir"] = path if path.is_absolute() else BASE_DIR / path

    cfg = HistSettings(**{**base.__dict__, **kw})
    _check(cfg)
    return cfg


def _check(cfg: HistSettings) -> None:
    if cfg.end_date and cfg.end_date < cfg.start_date:
        raise ConfigError("HIST_END_DATE is before HIST_START_DATE")
    if cfg.page_size < 1 or cfg.max_pages < 1 or cfg.retries < 0:
        raise ConfigError("HIST_PAGE_SIZE / HIST_MAX_PAGES must be >= 1 and HIST_RETRIES >= 0")
    if cfg.retention_keep_days < 1:
        raise ConfigError("HIST_RETENTION_KEEP_DAYS must be >= 1")
    cfg.retention_trigger(date(2000, 1, 1))   # validates the MM-DD format
