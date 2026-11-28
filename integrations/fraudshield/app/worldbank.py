from __future__ import annotations

import json
import math
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

API_ROOT = "https://api.worldbank.org/v2"
COUNTRY_CODES = {"UGA", "KEN", "TZA", "RWA", "BDI", "USA", "GBR"}
INDICATORS: dict[str, dict[str, str]] = {
    "NY.GDP.MKTP.KD.ZG": {"label": "GDP growth (annual %)"},
    "NY.GDP.PCAP.CD": {"label": "GDP per capita (current US$)"},
    "FP.CPI.TOTL.ZG": {"label": "Inflation, consumer prices (annual %)"},
    "PA.NUS.FCRF": {"label": "Official exchange rate (LCU per US$, period average)"},
    "SP.POP.TOTL": {"label": "Population, total"},
    "IT.NET.USER.ZS": {"label": "Individuals using the Internet (% of population)"},
    "IT.CEL.SETS.P2": {"label": "Mobile cellular subscriptions (per 100 people)"},
    "FX.OWN.TOTL.ZS": {"label": "Account ownership at a financial institution or with a mobile-money-service provider (% of population ages 15+)"},
    "FX.OWN.TOTL.FE.ZS": {"label": "Account ownership at a financial institution or with a mobile-money-service provider, female (% of population ages 15+)"},
    "FX.OWN.TOTL.MA.ZS": {"label": "Account ownership at a financial institution or with a mobile-money-service provider, male (% of population ages 15+)"},
}
CACHE_SECONDS = max(0, int(os.getenv("WORLDBANK_CACHE_SECONDS", "86400")))
REQUEST_TIMEOUT_SECONDS = max(2, int(os.getenv("WORLDBANK_TIMEOUT_SECONDS", "12")))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_numeric_or_null(value: Any) -> bool:
    return value is None or (
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))
    )


class WorldBankService:
    """Validated World Bank Indicators API v2 ingestion backed by the app's SQLite DB."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS wb_indicator_metadata(
                    code TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL DEFAULT '',
                    source_id TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '',
                    definition TEXT NOT NULL DEFAULT '', source_organization TEXT NOT NULL DEFAULT '',
                    frequency TEXT NOT NULL DEFAULT 'Not supplied by the Indicators API',
                    source_url TEXT NOT NULL, retrieved_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wb_observations(
                    country_code TEXT NOT NULL, indicator_code TEXT NOT NULL, year INTEGER NOT NULL,
                    value REAL, decimal INTEGER, observation_status TEXT NOT NULL DEFAULT '',
                    retrieved_at TEXT NOT NULL,
                    PRIMARY KEY(country_code, indicator_code, year)
                );
                CREATE TABLE IF NOT EXISTS wb_sync_status(
                    country_code TEXT NOT NULL, indicator_code TEXT NOT NULL,
                    last_attempt_at TEXT NOT NULL, last_success_at TEXT,
                    status TEXT NOT NULL, error_message TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(country_code, indicator_code)
                );
                CREATE INDEX IF NOT EXISTS idx_wb_observations_series
                    ON wb_observations(indicator_code, country_code, year);
                """
            )
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _request_json(url: str) -> Any:
        request = Request(
            url,
            headers={
                "User-Agent": "FraudShield/1.0 (World Bank public Indicators API client)",
                "Accept": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise ValueError(f"World Bank API returned HTTP {response.status}")
                payload = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("World Bank API request failed or returned invalid JSON") from exc
        if not isinstance(payload, list) or len(payload) != 2 or not isinstance(payload[0], dict):
            raise ValueError("World Bank API response had an unexpected structure")
        if not isinstance(payload[1], list):
            raise ValueError("World Bank API response did not contain a records array")
        return payload

    def _metadata(self, code: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            row = connection.execute("SELECT * FROM wb_indicator_metadata WHERE code=?", (code,)).fetchone()
            if row:
                return dict(row)
        finally:
            connection.close()

        url = f"{API_ROOT}/indicator/{quote(code, safe='.') }?format=json"
        _, rows = self._request_json(url)
        if not rows or not isinstance(rows[0], dict):
            raise ValueError("World Bank did not return metadata for this indicator")
        item = rows[0]
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        if item.get("id") != code or not isinstance(item.get("name"), str):
            raise ValueError("World Bank indicator metadata failed validation")
        metadata = {
            "code": code,
            "name": item["name"],
            "unit": str(item.get("unit") or ""),
            "source_id": str(source.get("id") or ""),
            "source_name": str(source.get("value") or ""),
            "definition": str(item.get("sourceNote") or ""),
            "source_organization": str(item.get("sourceOrganization") or ""),
            "frequency": "Not supplied by the Indicators API",
            "source_url": f"https://api.worldbank.org/v2/indicator/{code}?format=json",
            "retrieved_at": utc_now(),
        }
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO wb_indicator_metadata
                   (code,name,unit,source_id,source_name,definition,source_organization,frequency,source_url,retrieved_at)
                   VALUES(:code,:name,:unit,:source_id,:source_name,:definition,:source_organization,:frequency,:source_url,:retrieved_at)
                   ON CONFLICT(code) DO UPDATE SET name=excluded.name,unit=excluded.unit,
                   source_id=excluded.source_id,source_name=excluded.source_name,definition=excluded.definition,
                   source_organization=excluded.source_organization,frequency=excluded.frequency,
                   source_url=excluded.source_url,retrieved_at=excluded.retrieved_at""",
                metadata,
            )
            connection.commit()
        finally:
            connection.close()
        return metadata

    def _cache_is_fresh(self, country: str, code: str) -> bool:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT last_success_at FROM wb_sync_status WHERE country_code=? AND indicator_code=?",
                (country, code),
            ).fetchone()
        finally:
            connection.close()
        if not row or not row[0] or CACHE_SECONDS == 0:
            return False
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(row[0])).total_seconds()
        except (TypeError, ValueError):
            return False
        return 0 <= age < CACHE_SECONDS

    def _store_failure(self, country: str, code: str, message: str) -> None:
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO wb_sync_status(country_code,indicator_code,last_attempt_at,last_success_at,status,error_message)
                   VALUES(?,?,?,NULL,'ERROR',?)
                   ON CONFLICT(country_code,indicator_code) DO UPDATE SET
                   last_attempt_at=excluded.last_attempt_at,status='ERROR',error_message=excluded.error_message""",
                (country, code, utc_now(), message[:240]),
            )
            connection.commit()
        finally:
            connection.close()

    def _sync_series(self, code: str, countries: tuple[str, ...], start_year: int, end_year: int, force: bool) -> None:
        pending = tuple(c for c in countries if force or not self._cache_is_fresh(c, code))
        if not pending:
            return
        try:
            metadata = self._metadata(code)
            countries_path = ";".join(pending)
            date_range = f"{start_year}:{end_year}"
            url = f"{API_ROOT}/country/{countries_path}/indicator/{quote(code, safe='.') }?format=json&per_page=500&date={date_range}"
            _, rows = self._request_json(url)
            valid_rows: list[dict[str, Any]] = []
            for item in rows:
                if not isinstance(item, dict):
                    raise ValueError("World Bank observation was not an object")
                country_code = str(item.get("countryiso3code") or "").upper()
                year_raw = item.get("date")
                value = item.get("value")
                if country_code not in pending or not isinstance(year_raw, str) or not year_raw.isdigit():
                    raise ValueError("World Bank observation had an invalid country or year")
                year = int(year_raw)
                if year < start_year or year > end_year or not _is_numeric_or_null(value):
                    raise ValueError("World Bank observation failed year or value validation")
                indicator = item.get("indicator")
                if not isinstance(indicator, dict) or indicator.get("id") != code:
                    raise ValueError("World Bank observation did not match the requested indicator")
                valid_rows.append(
                    {
                        "country_code": country_code,
                        "indicator_code": code,
                        "year": year,
                        "value": value,
                        "decimal": item.get("decimal") if isinstance(item.get("decimal"), int) else None,
                        "observation_status": str(item.get("obs_status") or ""),
                        "retrieved_at": utc_now(),
                    }
                )
            requested_at = utc_now()
            connection = self._connect()
            try:
                for record in valid_rows:
                    connection.execute(
                        """INSERT INTO wb_observations
                           (country_code,indicator_code,year,value,decimal,observation_status,retrieved_at)
                           VALUES(:country_code,:indicator_code,:year,:value,:decimal,:observation_status,:retrieved_at)
                           ON CONFLICT(country_code,indicator_code,year) DO UPDATE SET
                           value=excluded.value,decimal=excluded.decimal,
                           observation_status=excluded.observation_status,retrieved_at=excluded.retrieved_at""",
                        record,
                    )
                for country in pending:
                    connection.execute(
                        """INSERT INTO wb_sync_status(country_code,indicator_code,last_attempt_at,last_success_at,status,error_message)
                           VALUES(?,?,?,?,?, '')
                           ON CONFLICT(country_code,indicator_code) DO UPDATE SET
                           last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,
                           status=excluded.status,error_message=''""",
                        (country, code, requested_at, requested_at, "CONNECTED"),
                    )
                connection.commit()
            finally:
                connection.close()
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else "World Bank query failed; existing observations were retained"
            for country in pending:
                self._store_failure(country, code, message)

    def sync(
        self,
        countries: Iterable[str] = ("UGA",),
        codes: Iterable[str] | None = None,
        start_year: int = 1960,
        end_year: int | None = None,
        force: bool = False,
    ) -> None:
        countries_tuple = tuple(dict.fromkeys(str(c).upper() for c in countries))
        code_tuple = tuple(dict.fromkeys(codes or INDICATORS.keys()))
        end_year = end_year or datetime.now(timezone.utc).year
        if not countries_tuple or len(countries_tuple) > 5 or any(c not in COUNTRY_CODES for c in countries_tuple):
            raise ValueError("Country must be selected from the supported ISO-3 country list")
        if not code_tuple or any(code not in INDICATORS for code in code_tuple):
            raise ValueError("Indicator code is not enabled for this data service")
        if not (1960 <= start_year <= end_year <= datetime.now(timezone.utc).year):
            raise ValueError("Invalid year range")
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(self._sync_series, code, countries_tuple, start_year, end_year, force) for code in code_tuple]
            for future in as_completed(futures):
                future.result()

    def _series(self, code: str, country: str, start_year: int | None = None, end_year: int | None = None) -> dict[str, Any]:
        connection = self._connect()
        try:
            metadata_row = connection.execute("SELECT * FROM wb_indicator_metadata WHERE code=?", (code,)).fetchone()
            status_row = connection.execute(
                "SELECT * FROM wb_sync_status WHERE country_code=? AND indicator_code=?", (country, code)
            ).fetchone()
            sql = "SELECT * FROM wb_observations WHERE country_code=? AND indicator_code=?"
            args: list[Any] = [country, code]
            if start_year is not None:
                sql += " AND year>=?"
                args.append(start_year)
            if end_year is not None:
                sql += " AND year<=?"
                args.append(end_year)
            sql += " ORDER BY year"
            observations = [dict(row) for row in connection.execute(sql, args).fetchall()]
        finally:
            connection.close()
        metadata = dict(metadata_row) if metadata_row else {
            "code": code,
            "name": INDICATORS[code]["label"],
            "unit": "",
            "source_id": "",
            "source_name": "",
            "definition": "",
            "source_organization": "",
            "frequency": "Not supplied by the Indicators API",
            "source_url": f"https://api.worldbank.org/v2/indicator/{code}?format=json",
            "retrieved_at": None,
        }
        valid = [item for item in observations if item["value"] is not None]
        latest = valid[-1] if valid else None
        status = dict(status_row) if status_row else {
            "country_code": country,
            "indicator_code": code,
            "last_attempt_at": None,
            "last_success_at": None,
            "status": "NOT_TESTED",
            "error_message": "",
        }
        stale = bool(status.get("last_success_at")) and (
            status.get("status") == "ERROR" or not self._cache_is_fresh(country, code)
        )
        return {
            "metadata": metadata,
            "country_code": country,
            "observations": observations,
            "latest_observation": latest,
            "observation_count": len(valid),
            "sync": {**status, "stale": stale},
        }

    def series(self, code: str, country: str, start_year: int | None = None, end_year: int | None = None) -> dict[str, Any]:
        return self._series(code, country, start_year, end_year)

    def overview(self, country: str = "UGA") -> dict[str, Any]:
        output = [self._series(code, country) for code in INDICATORS]
        statuses = [item["sync"] for item in output]
        successful = [status for status in statuses if status.get("last_success_at")]
        return {
            "country": country,
            "source": "World Bank Indicators API v2",
            "dataset": "World Development Indicators and linked indicator sources as identified in source metadata",
            "connected": bool(successful),
            "indicators": output,
            "retrieved_at": max((s["last_success_at"] for s in successful), default=None),
            "data_notice": "Country-level context only. It is not transaction evidence, a fraud label, or a fraud score input.",
        }

    def data_sources(self) -> dict[str, Any]:
        connection = self._connect()
        try:
            statuses = [dict(r) for r in connection.execute("SELECT * FROM wb_sync_status ORDER BY country_code,indicator_code")]
            count = connection.execute("SELECT COUNT(*) FROM wb_observations").fetchone()[0]
            missing_count = connection.execute("SELECT COUNT(*) FROM wb_observations WHERE value IS NULL").fetchone()[0]
            latest_year = connection.execute("SELECT MAX(year) FROM wb_observations WHERE value IS NOT NULL").fetchone()[0]
            indicators_retrieved = connection.execute("SELECT COUNT(DISTINCT code) FROM wb_indicator_metadata").fetchone()[0]
            series_statuses = [dict(r) for r in connection.execute(
                """SELECT s.country_code,s.indicator_code,s.status,s.last_attempt_at,s.last_success_at,s.error_message,
                          MAX(CASE WHEN o.value IS NOT NULL THEN o.year END) AS latest_observation_year,
                          MAX(CASE WHEN o.value IS NOT NULL THEN o.retrieved_at END) AS observation_retrieved_at
                   FROM wb_sync_status s LEFT JOIN wb_observations o
                     ON o.country_code=s.country_code AND o.indicator_code=s.indicator_code
                   GROUP BY s.country_code,s.indicator_code,s.status,s.last_attempt_at,s.last_success_at,s.error_message
                   ORDER BY s.country_code,s.indicator_code"""
            )]
        finally:
            connection.close()
        last_success = max((x["last_success_at"] for x in statuses if x["last_success_at"]), default=None)
        connected = any(x["last_success_at"] for x in statuses)
        errors = [x for x in statuses if x["status"] == "ERROR"]
        return {
            "sources": [
                {
                    "id": "world-bank-indicators-api-v2",
                    "name": "World Bank Indicators API v2",
                    "status": "CONNECTED" if connected else "NOT CONNECTED",
                    "connected": connected,
                    "endpoint": API_ROOT,
                    "datasets": sorted({x["source_name"] for x in self._metadata_sources()} - {""}) or ["World Development Indicators (metadata pending)"],
                    "source_organizations": sorted({x["source_organization"] for x in self._metadata_sources()} - {""}),
                    "configured_indicators": len(INDICATORS),
                    "indicators_with_metadata": indicators_retrieved,
                    "stored_observations": count,
                    "missing_observations": missing_count,
                    "latest_observation_year": latest_year,
                    "last_successful_sync": last_success,
                    "failed_queries": len(errors),
                    "series": series_statuses,
                    "errors": [{"country_code": x["country_code"], "indicator_code": x["indicator_code"], "last_attempt_at": x["last_attempt_at"], "message": x["error_message"]} for x in errors],
                    "source_url": "https://data.worldbank.org/",
                }
            ]
        }

    def _metadata_sources(self) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            return [dict(x) for x in connection.execute("SELECT DISTINCT source_name,source_organization FROM wb_indicator_metadata")]
        finally:
            connection.close()

    def trends(self, country: str, code: str, start_year: int, end_year: int) -> dict[str, Any]:
        item = self._series(code, country, start_year, end_year)
        return {
            "country_code": country,
            "indicator": item["metadata"],
            "observations": item["observations"],
            "sync": item["sync"],
            "source": "World Bank Indicators API v2",
        }

    def comparison(self, countries: tuple[str, ...], code: str, start_year: int, end_year: int) -> dict[str, Any]:
        items = [self._series(code, country, start_year, end_year) for country in countries]
        year_sets = [
            {int(o["year"]) for o in item["observations"] if o["value"] is not None}
            for item in items
        ]
        common = sorted(set.intersection(*year_sets)) if year_sets else []
        return {
            "indicator": items[0]["metadata"] if items else None,
            "countries": [
                {"country_code": item["country_code"], "observations": item["observations"], "sync": item["sync"]}
                for item in items
            ],
            "common_years": common,
            "source": "World Bank Indicators API v2",
            "comparison_note": "Only years with non-missing observations for every selected country are listed as common periods. Values remain in the source indicator's common unit.",
        }
