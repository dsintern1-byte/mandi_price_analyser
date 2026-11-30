"""GET /api/sources over HTTP (same fixture style as tests/test_dashboard.py)."""
import pytest
from fastapi.testclient import TestClient

from app import main
from app.database import get_db
from app.routes import dashboard
from app.services import ingest
from app.sources.base import Source, SourceResult, TransientError
from tests.test_ingest import rec
from tests.test_multisource_ingest import FakeSource, five


@pytest.fixture()
def client(session_factory, monkeypatch):
    good = FakeSource("datagov", 0, {**five(), "Soybean": TransientError("timeout")})
    off = FakeSource("enam", 90, usable=False, why="off (e-NAM has no documented public price API)", role="verification")
    ingest.run_refresh("cli", session_factory=session_factory, sources=[good])
    monkeypatch.setattr(dashboard, "build_sources", lambda: [good, off])

    def override():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[get_db] = override
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_sources_endpoint_shape(client):
    body = client.get("/api/sources").json()
    assert body["overall"] in ("healthy", "degraded") and body["freshness"] == "fresh"
    names = [s["name"] for s in body["sources"]]
    assert names == ["datagov", "enam"]
    g = body["sources"][0]
    assert g["health"] == "degraded" and g["last_success_at"] and g["records_total"] == 4
    assert set(g["commodities"]) == {"Wheat", "Mustard", "Bajra", "Soybean", "Gram"}
    assert g["commodities"]["Soybean"]["status"] == "failed"
    assert body["sources"][1]["health"] == "off"
    assert body["fallback"]["records"] == 4


def test_sources_endpoint_never_leaks_secrets(client):
    text = client.get("/api/sources").text
    assert "api-key=" not in text.lower() and "DATA_GOV_API_KEY=" not in text
