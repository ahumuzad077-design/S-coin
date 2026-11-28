from __future__ import annotations

import asyncio
import json
import os
import csv
import io
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from app.worldbank import COUNTRY_CODES, INDICATORS, WorldBankService

BASE = Path(__file__).resolve().parent.parent
DB_PATH = os.getenv("FRAUDSTOP_DB", str(BASE / "fraudstop.db"))
PUBLIC_ONLY_MODE = os.getenv("FRAUDSHIELD_PUBLIC_MODE", "1").strip().lower() not in {"0", "false", "off", "no"}
RELEASE_SHA = (
    os.getenv("FRAUDSHIELD_RELEASE_SHA")
    or os.getenv("GITHUB_SHA")
    or os.getenv("COMMIT_SHA")
    or "local"
).strip()
PUBLICLY_HIDDEN_ASSETS = {
    "/assets/evaluation.html",
    "/assets/evaluation.css",
    "/assets/evaluation.js",
}
if DB_PATH != ":memory:":
    Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="FraudShield AI",
    version="0.1.1",
    description="Public economic intelligence workspace; transaction data is unavailable until a real source is connected.",
)
app.mount("/assets", StaticFiles(directory=BASE / "web"), name="assets")

from app.network import router as network_router
from app.behavior import router as behavior_router
from app.tenant_api import router as tenant_api_router
from app.integration_api import router as integration_api_router
from app.connector_requests_api import router as connector_requests_router
from app.phishing_api import router as phishing_api_router
from app.onboarding_api import router as onboarding_api_router
from app.outbox_api import router as outbox_api_router
from app.core.tenant_store import tenant_store
from app.core.network_worker import ensure_network_outbox, run_network_worker

app.include_router(network_router)
app.include_router(behavior_router)
app.include_router(tenant_api_router)
app.include_router(integration_api_router)
app.include_router(connector_requests_router)
app.include_router(phishing_api_router)
app.include_router(onboarding_api_router)
app.include_router(outbox_api_router)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def audit(c: sqlite3.Connection, action: str, entity: str, details: dict[str, Any]) -> None:
    c.execute(
        "INSERT INTO audit_log(ts,actor,action,entity,details) VALUES(?,?,?,?,?)",
        (now(), "public-data-service", action, entity, json.dumps(details, sort_keys=True)),
    )


def risk_for(t: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]]]:
    score = 0
    reasons: list[dict[str, Any]] = []
    if t["amount"] >= 2_500_000:
        score += 25
        reasons.append({"code": "AMOUNT_SPIKE", "label": "High transaction amount", "points": 25, "detail": "Amount is above the configured UGX 2,500,000 rule threshold; this threshold is not statistically calibrated."})
    if t["new_beneficiary"]:
        score += 22
        reasons.append({"code": "NEW_BENEFICIARY", "label": "New beneficiary", "points": 22, "detail": "Beneficiary has not appeared in the history supplied to this assessment."})
    if t["velocity_1h"] >= 4:
        score += 20
        reasons.append({"code": "VELOCITY", "label": "Elevated transaction velocity", "points": 20, "detail": "Four or more transactions were observed in the supplied one-hour window."})
    if t["device_shared"]:
        score += 18
        reasons.append({"code": "SHARED_DEVICE", "label": "Device linked to multiple profiles", "points": 18, "detail": "The supplied device identifier appears on more than one profile."})
    if t["geo_mismatch"]:
        score += 15
        reasons.append({"code": "GEO_MISMATCH", "label": "Context mismatch", "points": 15, "detail": "Supplied location context differs from the recent profile pattern."})
    score = min(score, 100)
    band = "HIGH" if score >= 65 else "MEDIUM" if score >= 35 else "LOW"
    return score, band, reasons


def initialize_database() -> None:
    c = connect()
    try:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS transactions(
            id TEXT PRIMARY KEY, ts TEXT, customer_ref TEXT, beneficiary_ref TEXT,
            amount INTEGER, channel TEXT, new_beneficiary INTEGER, velocity_1h INTEGER,
            device_shared INTEGER, geo_mismatch INTEGER, status TEXT, score INTEGER,
            band TEXT, reasons TEXT, decision TEXT DEFAULT 'Pending',
            analyst_note TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS audit_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT,
            action TEXT, entity TEXT, details TEXT
        );
        """)
        legacy_example_ids = ("TX-80421", "TX-80420", "TX-80419", "TX-80418", "TX-80417", "TX-80416", "TX-80415", "TX-80414", "TX-80413", "TX-80412")
        slots = ",".join("?" for _ in legacy_example_ids)
        c.execute(f"DELETE FROM transactions WHERE id IN ({slots})", legacy_example_ids)
        c.execute(f"DELETE FROM audit_log WHERE entity IN ({slots})", legacy_example_ids)
        c.execute("DELETE FROM audit_log WHERE action='DEMO_SEED' AND entity='dataset'")
        c.commit()
    finally:
        c.close()


initialize_database()

world_bank = WorldBankService(DB_PATH)


class WorldBankRefresh(BaseModel):
    model_config = ConfigDict(extra="forbid")
    countries: list[str] = Field(default_factory=lambda: ["UGA"], min_length=1, max_length=5)
    indicators: list[str] | None = None
    start_year: StrictInt = Field(default=1960, ge=1960, le=2100)
    end_year: StrictInt | None = Field(default=None, ge=1960, le=2100)


def _validate_wb_selection(country: str, code: str | None = None) -> None:
    if country.upper() not in COUNTRY_CODES:
        raise HTTPException(422, "Country must be selected from the supported ISO-3 country list.")
    if code is not None and code not in INDICATORS:
        raise HTTPException(422, "Indicator code is not enabled for this data service.")


def _normalize_wb_country(country: str) -> str:
    return "UGA" if country.casefold() == "uganda" else country.upper()


def _safe_csv_text(value: object) -> str:
    text = str(value or "")
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


@app.get("/api/data-sources")
def data_sources():
    return world_bank.data_sources()


@app.get("/api/worldbank/{country_code}/overview")
def worldbank_overview(country_code: str):
    country = _normalize_wb_country(country_code)
    _validate_wb_selection(country)
    world_bank.sync(countries=(country,))
    return world_bank.overview(country)


@app.get("/api/worldbank/{country_code}/indicators")
def worldbank_indicators(country_code: str):
    country = _normalize_wb_country(country_code)
    _validate_wb_selection(country)
    world_bank.sync(countries=(country,))
    return {
        "country_code": country,
        "source": "World Bank Indicators API v2",
        "indicators": [world_bank.series(code, country) for code in INDICATORS],
    }


@app.get("/api/worldbank/{country_code}/trends")
def worldbank_trends(
    country_code: str,
    indicator: str = Query(...),
    start_year: int = Query(default=2000, ge=1960, le=2100),
    end_year: int = Query(default=datetime.now(timezone.utc).year, ge=1960, le=2100),
):
    country = _normalize_wb_country(country_code)
    _validate_wb_selection(country, indicator)
    if start_year > end_year:
        raise HTTPException(422, "start_year must be less than or equal to end_year.")
    if end_year > datetime.now(timezone.utc).year:
        raise HTTPException(422, "end_year cannot exceed the current year.")
    world_bank.sync(countries=(country,), codes=(indicator,), start_year=1960, end_year=datetime.now(timezone.utc).year)
    return world_bank.trends(country, indicator, start_year, end_year)


@app.get("/api/worldbank/country-comparison")
def worldbank_country_comparison(
    indicator: str = Query(...),
    countries: str = Query(default="UGA,KEN,TZA,RWA", max_length=32),
    start_year: int = Query(default=2000, ge=1960, le=2100),
    end_year: int = Query(default=datetime.now(timezone.utc).year, ge=1960, le=2100),
):
    country_list = tuple(dict.fromkeys(part.strip().upper() for part in countries.split(",") if part.strip()))
    if len(country_list) < 2 or len(country_list) > 5 or any(country not in COUNTRY_CODES for country in country_list):
        raise HTTPException(422, "Select two to five supported ISO-3 country codes.")
    _validate_wb_selection(country_list[0], indicator)
    if start_year > end_year:
        raise HTTPException(422, "start_year must be less than or equal to end_year.")
    if end_year > datetime.now(timezone.utc).year:
        raise HTTPException(422, "end_year cannot exceed the current year.")
    world_bank.sync(countries=country_list, codes=(indicator,), start_year=1960, end_year=datetime.now(timezone.utc).year)
    return world_bank.comparison(country_list, indicator, start_year, end_year)


@app.get("/api/worldbank/export.csv")
def export_worldbank_csv(
    country: str = Query(default="UGA"),
    indicator: str = Query(...),
    start_year: int = Query(default=1960, ge=1960, le=2100),
    end_year: int = Query(default=datetime.now(timezone.utc).year, ge=1960, le=2100),
):
    country = country.upper()
    _validate_wb_selection(country, indicator)
    if start_year > end_year or end_year > datetime.now(timezone.utc).year:
        raise HTTPException(422, "Invalid export year range.")
    world_bank.sync(countries=(country,), codes=(indicator,), start_year=1960, end_year=datetime.now(timezone.utc).year)
    result = world_bank.trends(country, indicator, start_year, end_year)
    metadata = result["indicator"]
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["country_code", "indicator_code", "indicator_name", "year", "value", "unit", "source", "source_organization", "observation_status", "retrieved_at"])
    for observation in result["observations"]:
        writer.writerow([
            country, indicator, _safe_csv_text(metadata["name"]), observation["year"],
            observation["value"] if observation["value"] is not None else "",
            _safe_csv_text(metadata["unit"]), _safe_csv_text(metadata["source_name"]),
            _safe_csv_text(metadata["source_organization"]), _safe_csv_text(observation["observation_status"]),
            observation["retrieved_at"],
        ])
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="worldbank-{country}-{indicator}-{start_year}-{end_year}.csv"'},
    )


@app.post("/api/worldbank/refresh")
def refresh_worldbank(payload: WorldBankRefresh):
    countries = tuple(dict.fromkeys(country.strip().upper() for country in payload.countries))
    indicators = tuple(dict.fromkeys(payload.indicators or INDICATORS.keys()))
    if any(country not in COUNTRY_CODES for country in countries):
        raise HTTPException(422, "Country must be selected from the supported ISO-3 country list.")
    if any(code not in INDICATORS for code in indicators):
        raise HTTPException(422, "One or more indicator codes are not enabled for this data service.")
    end_year = payload.end_year or datetime.now(timezone.utc).year
    if payload.start_year > end_year or end_year > datetime.now(timezone.utc).year:
        raise HTTPException(422, "Invalid World Bank refresh year range.")
    world_bank.sync(countries=countries, codes=indicators, start_year=payload.start_year, end_year=end_year, force=True)
    result = world_bank.data_sources()
    c = connect()
    try:
        audit(c, "WORLD_BANK_REFRESH", "worldbank", {
            "countries": list(countries),
            "indicators": list(indicators),
            "connected": any(source["connected"] for source in result["sources"]),
        })
        c.commit()
    finally:
        c.close()
    return result


@app.middleware("http")
async def secure_headers(request: Request, call_next):
    if PUBLIC_ONLY_MODE and request.url.path in PUBLICLY_HIDDEN_ASSETS:
        response = JSONResponse(status_code=404, content={"detail": "Not found"})
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
        "connect-src 'self' https://challenges.cloudflare.com; "
        "frame-src https://challenges.cloudflare.com; img-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; "
        "frame-ancestors https://*.manus.computer https://*.manus.space"
    )
    response.headers["X-FraudShield-Release"] = RELEASE_SHA
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def home():
    return FileResponse(BASE / "web" / "index.html")


@app.get("/manus-routes.json", include_in_schema=False)
def website_routes():
    return FileResponse(BASE / "web" / "manus-routes.json", media_type="application/json")


@app.get("/evaluation")
def evaluation_console():
    """Separate, authenticated API-backed synthetic evaluation interface."""
    return FileResponse(BASE / "web" / "evaluation.html")


@app.get("/bank-portal")
def bank_developer_portal():
    """Serve the authenticated bank developer workspace shell."""
    return FileResponse(BASE / "web" / "bank-portal.html")


@app.on_event("startup")
async def start_network_analysis_worker():
    ensure_network_outbox(tenant_store)
    app.state.network_analysis_task = asyncio.create_task(run_network_worker(tenant_store))


@app.on_event("shutdown")
async def stop_network_analysis_worker():
    task = getattr(app.state, "network_analysis_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "FraudShield AI",
        "mode": "public-data-only",
        "transaction_source": "NOT_CONNECTED",
        "release_sha": RELEASE_SHA,
        "timestamp": now(),
    }


@app.get("/api/overview")
def overview():
    c = connect()
    try:
        total = c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        bands = {r["band"]: r["n"] for r in c.execute("SELECT band,COUNT(*) n FROM transactions GROUP BY band")}
        amount = c.execute("SELECT COALESCE(SUM(amount),0) FROM transactions").fetchone()[0]
        open_cases = c.execute("SELECT COUNT(*) FROM transactions WHERE decision='Pending'").fetchone()[0]
        latest_row = c.execute("SELECT ts FROM transactions ORDER BY ts DESC LIMIT 1").fetchone()
    finally:
        c.close()
    return {
        "total_alerts": total, "high_risk": bands.get("HIGH", 0),
        "medium_risk": bands.get("MEDIUM", 0), "low_risk": bands.get("LOW", 0),
        "pending_review": open_cases, "amount_monitored_ugx": amount,
        "last_event": latest_row[0] if latest_row else None,
        "data_mode": "PUBLIC_DATA_ONLY" if total == 0 else "UNVERIFIED_TRANSACTION_DATA",
        "transaction_source_status": "NOT_CONNECTED" if total == 0 else "REVIEW_REQUIRED",
    }


@app.get("/api/transactions")
def transactions(q: str = "", band: str = "ALL", limit: int = Query(default=100, ge=1, le=250)):
    c = connect()
    try:
        rows = c.execute("SELECT * FROM transactions ORDER BY score DESC, ts DESC").fetchall()
    finally:
        c.close()
    out = []
    normalized_band = band.upper()
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item["reasons"])
        if normalized_band != "ALL" and item["band"] != normalized_band:
            continue
        if q and q.lower() not in json.dumps(item).lower():
            continue
        for key in ("new_beneficiary", "device_shared", "geo_mismatch"):
            item[key] = bool(item[key])
        out.append(item)
        if len(out) >= limit:
            break
    return {"items": out, "count": len(out)}


@app.get("/api/transactions/{tx_id}")
def transaction(tx_id: str):
    c = connect()
    try:
        row = c.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
    finally:
        c.close()
    if not row:
        raise HTTPException(404, "Transaction not found")
    item = dict(row)
    item["reasons"] = json.loads(item["reasons"])
    for key in ("new_beneficiary", "device_shared", "geo_mismatch"):
        item[key] = bool(item[key])
    return item


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(Escalated|Reviewed|False positive|Confirmed for investigation)$")
    note: str = Field(default="", max_length=1000)


@app.post("/api/transactions/{tx_id}/review")
def review(tx_id: str, payload: Review):
    c = connect()
    try:
        row = c.execute("SELECT id FROM transactions WHERE id=?", (tx_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Transaction not found")
        c.execute(
            "UPDATE transactions SET decision=?, analyst_note=? WHERE id=?",
            (payload.decision, payload.note.strip(), tx_id),
        )
        audit(c, "CASE_REVIEW", tx_id, {"decision": payload.decision, "note_length": len(payload.note)})
        c.commit()
    finally:
        c.close()
    return {"ok": True, "id": tx_id, "decision": payload.decision, "message": "Review saved to the local database."}


@app.get("/api/audit")
def audit_events():
    c = connect()
    try:
        rows = c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 100").fetchall()
        return {"items": [dict(row) for row in rows]}
    finally:
        c.close()


class ScoreRequest(BaseModel):
    """Strictly typed input prevents truthy strings and truncated numeric values."""
    model_config = ConfigDict(extra="forbid")
    amount: StrictInt = Field(ge=0, le=1_000_000_000_000)
    new_beneficiary: StrictBool
    velocity_1h: StrictInt = Field(ge=0, le=1000)
    device_shared: StrictBool
    geo_mismatch: StrictBool


@app.post("/api/score")
def score(payload: ScoreRequest):
    data = payload.model_dump()
    risk_score, band, reasons = risk_for(data)
    return {
        "score": risk_score,
        "band": band,
        "reasons": reasons,
        "explanation": "Deterministic illustrative rules only; not a trained model or a finding of fraud.",
    }


@app.exception_handler(sqlite3.OperationalError)
async def safe_storage_error(request: Request, exc: sqlite3.OperationalError):
    """Fail fast without reflecting database details or submitted event data."""
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "code": "TEMPORARY_STORAGE_UNAVAILABLE",
                "message": "Fraud Shield could not complete this request within its storage wait budget. Retry using the same event ID.",
            }
        },
        headers={"Retry-After": "1", "Cache-Control": "no-store"},
    )


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError):
    """Return validation metadata without reflecting submitted values or secrets."""
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {
                    "loc": list(error.get("loc", ())),
                    "msg": error.get("msg", "Invalid request field"),
                    "type": error.get("type", "value_error"),
                }
                for error in exc.errors()
            ]
        },
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(Exception)
async def safe_error(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content={"detail": "Unexpected server error. No sensitive details were returned."})


def _is_public_website_route(path: str) -> bool:
    """Only expose public context, the page shell, static assets, and tenant APIs."""
    return (
        path in {
            "/",
            "/bank-portal",
            "/manus-routes.json",
            "/api/health",
            "/api/data-sources",
            "/api/worldbank/{country_code}/overview",
            "/api/worldbank/{country_code}/indicators",
            "/api/worldbank/{country_code}/trends",
            "/api/worldbank/country-comparison",
            "/api/worldbank/export.csv",
            "/api/worldbank/refresh",
        }
        or path == "/assets"
        or path.startswith("/assets/")
        or path == "/api/v1"
        or path.startswith("/api/v1/")
    )


if PUBLIC_ONLY_MODE:
    app.router.routes = [
        route for route in app.router.routes
        if _is_public_website_route(getattr(route, "path", ""))
    ]
