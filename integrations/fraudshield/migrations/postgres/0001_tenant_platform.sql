-- FraudShield tenant-platform PostgreSQL baseline.
-- Generated from the current tenant-store, gateway, onboarding and outbox schemas.
-- Timestamps intentionally remain TEXT to preserve the application's existing ISO-8601 contract.

CREATE TABLE IF NOT EXISTS enterprise_tenants (
                    tenant_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'suspended')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS enterprise_api_credentials (
                    credential_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    actor_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN (
                        'platform_admin', 'tenant_admin', 'analyst', 'auditor', 'evaluator'
                    )),
                    key_hash TEXT NOT NULL UNIQUE,
                    label TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'revoked')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    revoked_at TEXT,
                    last_used_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_credentials_tenant
                    ON enterprise_api_credentials(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_events (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    subject_ref TEXT,
                    correlation_id TEXT,
                    attributes_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_events_tenant_time
                    ON enterprise_events(tenant_id, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_graph_nodes (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, node_id)
                );

                CREATE INDEX IF NOT EXISTS idx_graph_nodes_tenant_type
                    ON enterprise_graph_nodes(tenant_id, node_type);

                CREATE TABLE IF NOT EXISTS enterprise_graph_edges (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    edge_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    source_node_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    target_node_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    relationship_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    amount_minor BIGINT,
                    currency TEXT,
                    PRIMARY KEY(tenant_id, edge_id),
                    UNIQUE(tenant_id, event_id, source_node_id, target_node_id, relationship_type),
                    FOREIGN KEY(tenant_id, event_id)
                        REFERENCES enterprise_events(tenant_id, event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_graph_edges_tenant_source_time
                    ON enterprise_graph_edges(tenant_id, source_node_id, occurred_at DESC);

                CREATE INDEX IF NOT EXISTS idx_graph_edges_tenant_target_time
                    ON enterprise_graph_edges(tenant_id, target_node_id, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_tenant_modules (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    module_key TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
                    enabled_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, module_key)
                );

                CREATE TABLE IF NOT EXISTS enterprise_assessments (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    assessment_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    module_key TEXT NOT NULL,
                    detector_version TEXT NOT NULL,
                    priority_score INTEGER NOT NULL CHECK(priority_score BETWEEN 0 AND 100),
                    severity TEXT NOT NULL,
                    findings_json TEXT NOT NULL,
                    explanation TEXT NOT NULL,
                    needs_human_review INTEGER NOT NULL CHECK(needs_human_review IN (0, 1)),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, assessment_id),
                    UNIQUE(tenant_id, event_id, module_key),
                    FOREIGN KEY(tenant_id, event_id)
                        REFERENCES enterprise_events(tenant_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS enterprise_alerts (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    alert_id TEXT NOT NULL,
                    assessment_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new'
                        CHECK(status IN ('new', 'triaged', 'investigating', 'resolved')),
                    created_at TEXT NOT NULL,
                    review_label TEXT,
                    review_note TEXT,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    PRIMARY KEY(tenant_id, alert_id),
                    UNIQUE(tenant_id, assessment_id),
                    FOREIGN KEY(tenant_id, assessment_id)
                        REFERENCES enterprise_assessments(tenant_id, assessment_id)
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_alerts_tenant_status
                    ON enterprise_alerts(tenant_id, status, created_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_case_notes (
                    tenant_id TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    alert_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    note_text TEXT NOT NULL CHECK(length(note_text) <= 2000),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, note_id),
                    FOREIGN KEY(tenant_id, alert_id)
                        REFERENCES enterprise_alerts(tenant_id, alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_case_notes_alert_time
                    ON enterprise_case_notes(tenant_id, alert_id, created_at);

                CREATE TABLE IF NOT EXISTS enterprise_alert_status_history (
                    tenant_id TEXT NOT NULL,
                    history_id TEXT NOT NULL,
                    alert_id TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL
                        CHECK(to_status IN ('new', 'triaged', 'investigating', 'resolved')),
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, history_id),
                    FOREIGN KEY(tenant_id, alert_id)
                        REFERENCES enterprise_alerts(tenant_id, alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_alert_status_history_alert_time
                    ON enterprise_alert_status_history(tenant_id, alert_id, created_at);

                CREATE TABLE IF NOT EXISTS enterprise_intelligence_consortia (
                    consortium_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'suspended')),
                    policy_version TEXT NOT NULL,
                    minimum_independent_sources INTEGER NOT NULL DEFAULT 2
                        CHECK(minimum_independent_sources BETWEEN 2 AND 5),
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS enterprise_intelligence_memberships (
                    consortium_id TEXT NOT NULL
                        REFERENCES enterprise_intelligence_consortia(consortium_id),
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'active', 'suspended', 'revoked')),
                    agreement_version TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    approved_by TEXT,
                    approved_at TEXT,
                    revoked_by TEXT,
                    revoked_at TEXT,
                    PRIMARY KEY(consortium_id, tenant_id)
                );

                CREATE INDEX IF NOT EXISTS idx_intel_membership_tenant_status
                    ON enterprise_intelligence_memberships(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_shared_intelligence (
                    indicator_id TEXT PRIMARY KEY,
                    consortium_id TEXT NOT NULL
                        REFERENCES enterprise_intelligence_consortia(consortium_id),
                    contributor_tenant_id TEXT NOT NULL
                        REFERENCES enterprise_tenants(tenant_id),
                    entity_type TEXT NOT NULL
                        CHECK(entity_type IN ('account', 'beneficiary', 'device', 'wallet', 'merchant', 'agent')),
                    reference_digest TEXT NOT NULL,
                    pattern_code TEXT NOT NULL,
                    source_alert_id TEXT NOT NULL,
                    agreement_version TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'active', 'revoked', 'expired')),
                    proposed_by TEXT NOT NULL,
                    proposed_at TEXT NOT NULL,
                    approved_by TEXT,
                    approved_at TEXT,
                    expires_at TEXT NOT NULL,
                    revoked_by TEXT,
                    revoked_at TEXT,
                    revoke_reason_code TEXT,
                    UNIQUE(consortium_id, contributor_tenant_id, entity_type, reference_digest, pattern_code, source_alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_shared_intel_lookup
                    ON enterprise_shared_intelligence(
                        consortium_id, entity_type, reference_digest, status, expires_at
                    );

                CREATE INDEX IF NOT EXISTS idx_shared_intel_contributor
                    ON enterprise_shared_intelligence(contributor_tenant_id, status, proposed_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_phishing_protected_domains (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    domain TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, domain)
                );

                CREATE INDEX IF NOT EXISTS idx_phishing_domains_tenant
                    ON enterprise_phishing_protected_domains(tenant_id, domain);

                CREATE TABLE IF NOT EXISTS enterprise_tenant_audit (
                    audit_id BIGSERIAL PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    entity_ref TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_audit_tenant_time
                    ON enterprise_tenant_audit(tenant_id, occurred_at DESC);
CREATE TABLE IF NOT EXISTS enterprise_network_outbox (
                    tenant_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'processing', 'completed', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT,
                    manual_retry_count INTEGER NOT NULL DEFAULT 0,
                    last_requeued_at TEXT,
                    last_requeued_by TEXT,
                    next_attempt_at TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    PRIMARY KEY(tenant_id, event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_network_outbox_pending
                    ON enterprise_network_outbox(status, created_at);
CREATE TABLE IF NOT EXISTS enterprise_integration_connectors (
                    connector_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    source_system TEXT NOT NULL,
                    allowed_event_types_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'revoked')),
                    provisioned_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    revoked_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_connectors_tenant_status
                    ON enterprise_integration_connectors(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_nonces (
                    connector_id TEXT NOT NULL
                        REFERENCES enterprise_integration_connectors(connector_id),
                    nonce TEXT NOT NULL,
                    signed_timestamp INTEGER NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY(connector_id, nonce)
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_nonces_received
                    ON enterprise_gateway_nonces(received_at);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_usage (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    period TEXT NOT NULL CHECK(period IN ('minute', 'day')),
                    window_key TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0 CHECK(request_count >= 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, period, window_key)
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_usage_updated
                    ON enterprise_gateway_usage(updated_at);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_tenant_limits (
                    tenant_id TEXT PRIMARY KEY REFERENCES enterprise_tenants(tenant_id),
                    requests_per_minute INTEGER NOT NULL CHECK(requests_per_minute BETWEEN 1 AND 1000000),
                    daily_quota INTEGER NOT NULL CHECK(daily_quota BETWEEN 1 AND 1000000000),
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
CREATE TABLE IF NOT EXISTS enterprise_bank_profiles (
                    tenant_id TEXT PRIMARY KEY
                        REFERENCES enterprise_tenants(tenant_id),
                    legal_name TEXT NOT NULL,
                    country_code TEXT NOT NULL,
                    licence_reference TEXT NOT NULL,
                    core_banking_platform TEXT NOT NULL,
                    onboarding_status TEXT NOT NULL DEFAULT 'submitted'
                        CHECK(onboarding_status IN (
                            'submitted', 'in_review', 'sandbox', 'approved', 'rejected'
                        )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    review_note TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_bank_profiles_status
                    ON enterprise_bank_profiles(onboarding_status, created_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_bank_integrations (
                    tenant_id TEXT PRIMARY KEY
                        REFERENCES enterprise_tenants(tenant_id),
                    connection_type TEXT NOT NULL
                        CHECK(connection_type IN (
                            'rest_api', 'soap', 'message_queue',
                            'secure_file', 'private_link'
                        )),
                    core_banking_platform TEXT NOT NULL,
                    source_environment TEXT NOT NULL DEFAULT 'sandbox'
                        CHECK(source_environment IN ('sandbox', 'production')),
                    status TEXT NOT NULL DEFAULT 'configured_unverified'
                        CHECK(status IN ('configured_unverified', 'validation_passed', 'disabled')),
                    configured_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

-- Outbox scheduling and lease indexes.
CREATE INDEX IF NOT EXISTS idx_network_outbox_due
    ON enterprise_network_outbox(status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_network_outbox_lease
    ON enterprise_network_outbox(status, lease_expires_at);
