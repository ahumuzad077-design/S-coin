from __future__ import annotations
import json, os, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent
PORT = int(os.getenv("PORT", "8080"))
SERVICES = [
    {"id":"scoin","name":"S Coin","kind":"Blockchain and wallet","description":"Digital-asset wallet, Cosmos chain source and market integrations.","url_key":"SCOIN_PUBLIC_URL","health_key":"SCOIN_HEALTH_URL","health_default":"http://scoin-web/healthz","note":"The chain is a development/testnet scaffold. Public network launch is a separate, gated operation."},
    {"id":"sentinel","name":"Sentinel AI","kind":"Trading software","description":"AI-assisted multi-market trading console and risk workflows.","url_key":"SENTINEL_PUBLIC_URL","health_key":"SENTINEL_HEALTH_URL","health_default":"http://sentinel:8000/healthz","note":"Paper trading is the default. Live execution remains disabled unless separately reviewed and configured."},
    {"id":"meridian","name":"MERIDIAN","kind":"Securities operations API","description":"Issuer onboarding, review workflows and auditable securities administration.","url_key":"MERIDIAN_PUBLIC_URL","health_key":"MERIDIAN_HEALTH_URL","health_default":"https://meridian:8443/healthz","note":"This is not an authorised securities exchange and does not enable securities trading."},
    {"id":"fraudshield","name":"FraudShield AI","kind":"Financial security","description":"Tenant-scoped fraud monitoring, bank integration and investigator workflows.","url_key":"FRAUDSHIELD_PUBLIC_URL","health_key":"FRAUDSHIELD_HEALTH_URL","health_default":"http://fraudshield:3000/api/health","note":"No live bank feed is configured by default. Use synthetic or authorised evaluation events until a bank integration is approved."}
]

def check_health(url: str) -> str:
    if not url:
        return "not_configured"
    try:
        req = urllib.request.Request(url, headers={"User-Agent":"S-Coin-Ecosystem-Portal/1.0"})
        with urllib.request.urlopen(req, timeout=2) as response:
            return "online" if 200 <= response.status < 400 else "degraded"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return "unreachable"

class Handler(BaseHTTPRequestHandler):
    server_version = "S-Coin-Ecosystem-Portal"
    def send_body(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            self.send_body(200, "text/html; charset=utf-8", (ROOT / "index.html").read_bytes())
            return
        if self.path == "/healthz":
            self.send_body(200, "application/json", b'{"ok":true}')
            return
        if self.path == "/api/status":
            services = []
            for item in SERVICES:
                services.append({
                    "id":item["id"],"name":item["name"],"kind":item["kind"],
                    "description":item["description"],"url":os.getenv(item["url_key"],"").strip(),
                    "status":check_health(os.getenv(item["health_key"],item["health_default"]).strip()),
                    "note":item["note"]
                })
            self.send_body(200, "application/json; charset=utf-8",
                           json.dumps({"services":services},separators=(",",":")).encode())
            return
        self.send_body(404, "application/json", b'{"error":"not found"}')
    def log_message(self, fmt: str, *args: object) -> None:
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
