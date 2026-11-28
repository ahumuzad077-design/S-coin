-- Track HMAC key versions and the bounded primary/_NEXT overlap lifecycle.
-- The raw secret remains exclusively in the runtime secret manager.
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS active_secret_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS active_secret_fingerprint TEXT;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS active_secret_issued_at TEXT;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS next_secret_version INTEGER;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS next_secret_fingerprint TEXT;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS rotation_started_at TEXT;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS rotation_expires_at TEXT;
ALTER TABLE enterprise_gateway_connector_security
    ADD COLUMN IF NOT EXISTS last_secret_rotated_at TEXT;
