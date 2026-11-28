-- Approved bank-portal schema additions. Defaults preserve compatibility with existing rows.
ALTER TABLE enterprise_api_credentials
    ADD COLUMN IF NOT EXISTS environment TEXT NOT NULL DEFAULT 'development'
        CHECK (environment IN ('development', 'staging', 'production'));

ALTER TABLE enterprise_bank_profiles
    ADD COLUMN IF NOT EXISTS core_banking_version TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS connection_type TEXT
        CHECK (connection_type IN ('rest_api', 'soap', 'message_queue', 'secure_file', 'private_link')),
    ADD COLUMN IF NOT EXISTS iso8583_version TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS iso8583_profile TEXT NOT NULL DEFAULT '';

ALTER TABLE enterprise_bank_integrations
    ADD COLUMN IF NOT EXISTS integration_id TEXT,
    ADD COLUMN IF NOT EXISTS core_banking_version TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS iso8583_version TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS iso8583_profile TEXT NOT NULL DEFAULT '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_bank_integrations_integration_id
    ON enterprise_bank_integrations(integration_id)
    WHERE integration_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS enterprise_bank_documents (
    document_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
    kind TEXT NOT NULL CHECK (kind IN ('documentation', 'redacted_sample')),
    filename TEXT NOT NULL CHECK (
        length(filename) BETWEEN 1 AND 255
        AND filename !~ '[/\\\\]'
        AND filename !~ '[[:cntrl:]]'
        AND filename NOT IN ('.', '..')
    ),
    content_type TEXT NOT NULL CHECK (length(content_type) BETWEEN 1 AND 255),
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    byte_size BIGINT NOT NULL CHECK (byte_size >= 0),
    content BYTEA NOT NULL,
    uploaded_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (octet_length(content) = byte_size)
);

CREATE INDEX IF NOT EXISTS idx_bank_documents_tenant_time
    ON enterprise_bank_documents(tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS enterprise_bank_public_submission_events (
    event_id TEXT PRIMARY KEY,
    ip_digest TEXT NOT NULL CHECK (ip_digest ~ '^[0-9a-f]{64}$'),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_bank_public_submission_digest_time
    ON enterprise_bank_public_submission_events(ip_digest, occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_bank_public_submission_time
    ON enterprise_bank_public_submission_events(occurred_at);
