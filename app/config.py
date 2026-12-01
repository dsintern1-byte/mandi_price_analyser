from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent  # project root (where .env lives)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "mandi_user"
    db_password: str = ""
    db_name: str = "mandi_dashboard"
    # Optional full override (used by tests, e.g. sqlite+pysqlite:///:memory:)
    database_url: str | None = None

    mandi_api_url: str = "https://api.dharun.dev/v1/mandi"
    api_timeout_seconds: int = 30
    api_page_limit: int = 1000  # legacy mirror documents a maximum page size of 1000
    # 1 = exactly what your working fatch_mandi_data.py does (one request per commodity).
    # Raise only after confirming the API supports `offset` (see README, Stage 2 notes).
    api_max_pages: int = 1
    api_retries: int = 3

    # ---- Multi-source collection ------------------------------------------------------------
    # Primary: official data.gov.in (Agmarknet) mandi price API. Needs a free personal API key
    # from data.gov.in (My Account -> API Key). Never commit the key; put it in .env.
    data_gov_api_key: str = ""
    data_gov_base_url: str = "https://api.data.gov.in/resource"
    data_gov_resource_id: str = "9ef84268-d588-465a-a308-a864a43d0070"   # Current daily mandi prices
    # Additional: variety-wise daily market prices. Resource id is NOT verified by the project;
    # confirm it on data.gov.in (dataset -> API tab) or with `python -m scripts.check_sources`.
    data_gov_variety_resource_id: str = "35985678-0d79-46b4-9ed6-6f13308a1d24"
    data_gov_variety_enabled: bool = True
    data_gov_page_size: int = 500
    data_gov_max_pages: int = 20

    legacy_source_enabled: bool = True        # the original api.dharun.dev mirror (mandi_api_url)

    # Secondary verification (never writes prices). e-NAM has no documented public price API,
    # so this stays off until you point it at a JSON endpoint you have access to.
    enam_enabled: bool = False
    enam_data_url: str = ""
    enam_records_key: str = "data"
    enam_probe_url: str = "https://enam.gov.in/web/"
    verify_tolerance_pct: float = 10.0

    # Shared HTTP behaviour for every source
    source_connect_timeout: int = 10
    source_read_timeout: int = 30
    source_retries: int = 3                   # extra attempts after the first
    source_backoff_seconds: float = 1.5       # 1.5s, 3s, 6s ... (Retry-After is honoured)
    # If one source fails on this many commodities in a row, skip it for the rest of the run.
    source_trip_after: int = 2
    # False = ask the next source only when a higher-priority one gave nothing for a commodity.
    # True  = also collect from every enabled additional source (more varieties, more requests).
    merge_all_sources: bool = False

    refresh_interval_hours: int = 3
    target_state: str = "Rajasthan"
    cors_origins: str = "http://localhost:8000"

    # Stage 5 (production)
    app_env: str = "development"          # "production" enables long-lived static caching
    docs_enabled: bool = True             # set DOCS_ENABLED=false to hide /docs and /redoc
    manual_refresh_cooldown_seconds: int = 60  # protects the upstream API from button spam

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_url:
            return self.database_url
        pwd = quote_plus(self.db_password)
        return (
            f"mysql+pymysql://{self.db_user}:{pwd}@{self.db_host}:{self.db_port}"
            f"/{self.db_name}?charset=utf8mb4"
        )

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
