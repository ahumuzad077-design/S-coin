from fastapi.testclient import TestClient

from app import worldbank as wb
from app.main import app, world_bank


def fake_payload(url):
    code = next(code for code in wb.INDICATORS if code in url)
    if "/indicator/" in url and "/country/" not in url:
        return [
            {"page": 1, "pages": 1, "per_page": "50", "total": 1},
            [{
                "id": code,
                "name": "Test indicator",
                "unit": "unit from source",
                "source": {"id": "2", "value": "World Development Indicators"},
                "sourceNote": "Verified test definition",
                "sourceOrganization": "World Bank",
                "topics": [],
            }],
        ]
    return [
        {"page": 1, "pages": 1, "per_page": "500", "total": 2},
        [
            {"countryiso3code": "UGA", "date": "2023", "value": None, "decimal": 1, "obs_status": "", "indicator": {"id": code, "value": "Test indicator"}},
            {"countryiso3code": "UGA", "date": "2024", "value": 12.5, "decimal": 1, "obs_status": "", "indicator": {"id": code, "value": "Test indicator"}},
        ],
    ]


def test_ingestion_stores_real_shape_metadata_observations_and_cache(tmp_path, monkeypatch):
    service = wb.WorldBankService(str(tmp_path / "worldbank.db"))
    calls = []

    def request(url):
        calls.append(url)
        return fake_payload(url)

    monkeypatch.setattr(service, "_request_json", request)
    code = "NY.GDP.MKTP.KD.ZG"
    service.sync(countries=("UGA",), codes=(code,), start_year=1960, end_year=2026)
    first_count = len(calls)
    assert first_count == 2
    series = service.series(code, "UGA")
    assert series["metadata"]["name"] == "Test indicator"
    assert series["metadata"]["source_name"] == "World Development Indicators"
    assert series["latest_observation"]["year"] == 2024
    assert series["latest_observation"]["value"] == 12.5
    assert series["observation_count"] == 1
    assert any(row["year"] == 2023 and row["value"] is None for row in series["observations"])
    assert series["sync"]["status"] == "CONNECTED"
    source = service.data_sources()["sources"][0]
    assert source["connected"] is True
    assert source["missing_observations"] == 1
    assert source["source_organizations"] == ["World Bank"]
    assert source["series"][0]["latest_observation_year"] == 2024

    service.sync(countries=("UGA",), codes=(code,), start_year=1960, end_year=2026)
    assert len(calls) == first_count


def test_failed_refresh_preserves_last_good_values_and_marks_stale(tmp_path, monkeypatch):
    service = wb.WorldBankService(str(tmp_path / "worldbank.db"))
    monkeypatch.setattr(service, "_request_json", fake_payload)
    code = "NY.GDP.MKTP.KD.ZG"
    service.sync(countries=("UGA",), codes=(code,), start_year=1960, end_year=2026)
    monkeypatch.setattr(service, "_request_json", lambda _url: (_ for _ in ()).throw(ValueError("upstream not available")))
    service.sync(countries=("UGA",), codes=(code,), start_year=1960, end_year=2026, force=True)
    series = service.series(code, "UGA")
    assert series["latest_observation"]["value"] == 12.5
    assert series["sync"]["status"] == "ERROR"
    assert series["sync"]["stale"] is True
    assert service.data_sources()["sources"][0]["connected"] is True
    assert service.data_sources()["sources"][0]["failed_queries"] == 1


def test_invalid_world_bank_observation_is_not_stored(tmp_path, monkeypatch):
    service = wb.WorldBankService(str(tmp_path / "worldbank.db"))
    def invalid_payload(url):
        code = next(code for code in wb.INDICATORS if code in url)
        if "/country/" not in url:
            return fake_payload(url)
        return [{"page": 1, "pages": 1, "total": 1}, [
            {"countryiso3code": "UGA", "date": "2024", "value": float("nan"), "indicator": {"id": code}}
        ]]
    monkeypatch.setattr(service, "_request_json", invalid_payload)
    code = "NY.GDP.MKTP.KD.ZG"
    service.sync(countries=("UGA",), codes=(code,), start_year=1960, end_year=2026)
    series = service.series(code, "UGA")
    assert series["observations"] == []
    assert series["sync"]["status"] == "ERROR"


def test_world_bank_api_routes_validate_selection_without_network(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(world_bank, "sync", lambda **_kwargs: None)
    monkeypatch.setattr(world_bank, "overview", lambda country: {"country": country, "connected": False, "indicators": []})
    monkeypatch.setattr(world_bank, "series", lambda code, country: {"country_code": country, "indicator": {"code": code}})
    monkeypatch.setattr(world_bank, "data_sources", lambda: {"sources": [{"connected": False}]})
    monkeypatch.setattr(world_bank, "trends", lambda country, code, start, end: {
        "indicator": {"name": "Test indicator", "unit": "", "source_name": "World Development Indicators", "source_organization": "World Bank"},
        "observations": [{"year": 2024, "value": 12.5, "observation_status": "", "retrieved_at": "2026-10-30T00:00:00Z"}],
    })
    response = client.get("/api/worldbank/UGA/overview")
    assert response.status_code == 200
    assert response.json()["country"] == "UGA"
    assert client.get("/api/worldbank/uganda/overview").json()["country"] == "UGA"
    assert len(client.get("/api/worldbank/uganda/indicators").json()["indicators"]) == 10
    assert client.get("/api/worldbank/XXX/overview").status_code == 422
    assert client.get("/api/worldbank/UGA/trends", params={"indicator": "NOT-A-CODE"}).status_code == 422
    assert client.get("/api/worldbank/country-comparison", params={"indicator": "NY.GDP.MKTP.KD.ZG", "countries": "UGA,XXX"}).status_code == 422
    assert client.post("/api/worldbank/refresh", json={"countries": ["UGA"], "indicators": ["NOT-A-CODE"]}).status_code == 422
    refresh = client.post("/api/worldbank/refresh", json={"countries": ["UGA"], "indicators": ["NY.GDP.MKTP.KD.ZG"], "start_year": 2010})
    assert refresh.status_code == 200
    assert refresh.json()["sources"][0]["connected"] is False
    assert client.get("/api/data-sources").status_code == 200
    csv_response = client.get("/api/worldbank/export.csv", params={"indicator": "NY.GDP.MKTP.KD.ZG", "start_year": 2024, "end_year": 2025})
    assert csv_response.status_code == 200
    assert "text/csv" in csv_response.headers["content-type"]
    assert "2024,12.5" in csv_response.text
    assert client.get("/api/worldbank/export.csv", params={"indicator": "NY.GDP.MKTP.KD.ZG", "end_year": 2099}).status_code == 422
    html = client.get("/").text
    assert 'id="page-country-context"' in html and 'id="country-workspace"' in html
    assert "No records are generated by this interface" in html
    assert "simulator" not in html.lower()
    assert "synthetic" not in html.lower()
    assert client.get("/assets/worldbank.js").status_code == 200


def test_indicators_registry_contains_expected_codes_and_sources():
    expected = {
        "NY.GDP.MKTP.KD.ZG", "NY.GDP.PCAP.CD", "FP.CPI.TOTL.ZG", "PA.NUS.FCRF",
        "SP.POP.TOTL", "IT.NET.USER.ZS", "IT.CEL.SETS.P2", "FX.OWN.TOTL.ZS",
        "FX.OWN.TOTL.FE.ZS", "FX.OWN.TOTL.MA.ZS",
    }
    assert set(wb.INDICATORS) == expected
    assert wb.API_ROOT == "https://api.worldbank.org/v2"
