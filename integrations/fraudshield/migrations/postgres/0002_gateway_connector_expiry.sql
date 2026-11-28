-- Per-connector sandbox lease expiry. The HMAC secret itself remains in
-- the deployment secret manager and is never stored in this table.
CREATE TABLE IF NOT EXISTS enterprise_gateway_connector_security (
    connector_id TEXT PRIMARY KEY
        REFERENCES enterprise_integration_connectors(connector_id),
    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
    expires_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gateway_connector_security_expiry
    ON enterprise_gateway_connector_security(expires_at, connector_id);
