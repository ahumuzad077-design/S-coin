from __future__ import annotations

from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenant_store import TenantDataStore
from app.core.tenancy import Permission, Role, TenantContext, TenantContextError
from app.main import app
from app.modules.base import ModuleKey, Severity
from app.modules.phishing import (
    PhishingDetectionModule,
    analyse_email_features,
    analyse_url_features,
    canonical_domain,
)
from app.tenant_api import get_store


def make_context(
    tenant_id: str = "phishing-alpha",
    role: Role = Role.ANALYST,
) -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="synthetic-phishing-analyst",
        roles=frozenset({role}),
        auth_method="unit-test",
    )


def make_event(
    event_type: EventType,
    attributes: dict,
    *,
    context: TenantContext | None = None,
):
    owner = context or make_context()
    event = EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime.now(timezone.utc),
        source="synthetic-phishing-test",
        attributes=attributes,
    )
    return bind_event_to_tenant(event, context=owner)


def suspicious_email() -> str:
    return (
        'From: "PayPal Security" <notice@paypai.com>\r\n'
        "Reply-To: reply@unrelated-mail.test\r\n"
        "Authentication-Results: mx.receiver.test; spf=fail; dkim=fail; dmarc=fail\r\n"
        "Subject: Urgent - verify now\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="phishing-test-boundary"\r\n'
        "\r\n"
        "--phishing-test-boundary\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Your account is suspended. Verify now at https://paypai.com/login/verify\r\n"
        "--phishing-test-boundary\r\n"
        "Content-Type: application/pdf\r\n"
        'Content-Disposition: attachment; filename="invoice.pdf"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        "JVBERi0xLjQKJUVPRgo=\r\n"
        "--phishing-test-boundary--\r\n"
    )


def test_protected_domain_validation_normalises_dns_and_rejects_urls_and_ip_addresses():
    assert canonical_domain("WWW.Example.COM.") == "www.example.com"
    assert canonical_domain("münich.example") == "xn--mnich-kva.example"
    with pytest.raises(ValueError):
        canonical_domain("https://example.com/login")
    with pytest.raises(ValueError):
        canonical_domain("127.0.0.1")


def test_url_analysis_detects_brand_lookalike_without_fetching_or_retaining_url():
    features, host = analyse_url_features(
        "https://paypai.com/login/verify?session=secret-value",
        ["paypal.com"],
    )

    assert host == "paypai.com"
    assert features["brand_domain_mismatch"] is True
    assert features["brand_similarity_score"] >= 76
    assert features["https"] is True
    assert features["suspicious_path_term_count"] >= 2
    assert "session=secret-value" not in str(features)


def test_url_analysis_detects_userinfo_ip_punycode_and_nonstandard_port():
    features, host = analyse_url_features("http://trusted.example@127.0.0.1:8088/login")

    assert host == "127.0.0.1"
    assert features["userinfo_present"] is True
    assert features["ip_literal"] is True
    assert features["non_public_ip_literal"] is True
    assert features["unusual_port"] is True
    assert features["https"] is False

    internationalised, _ = analyse_url_features("https://xn--pple-43d.com/")
    assert internationalised["punycode"] is True


def test_url_analysis_rejects_non_web_schemes_malformed_hosts_and_oversized_input():
    with pytest.raises(ValueError):
        analyse_url_features("javascript:alert(1)")
    with pytest.raises(ValueError):
        analyse_url_features("file:///etc/passwd")
    with pytest.raises(ValueError):
        analyse_url_features("https:///missing-host")
    with pytest.raises(ValueError):
        analyse_url_features("https://example.com/" + "a" * 5000)


def test_benign_protected_domain_does_not_trigger_brand_mismatch():
    features, host = analyse_url_features("https://www.paypal.com/signin", ["paypal.com"])
    assert host == "www.paypal.com"
    assert features["brand_domain_mismatch"] is False
    assert features["brand_similarity_score"] == 0


def test_email_parser_extracts_only_bounded_header_body_and_attachment_metadata():
    features = analyse_email_features(suspicious_email(), ["paypal.com"])

    assert features["spf_fail"] is True
    assert features["dkim_fail"] is True
    assert features["dmarc_fail"] is True
    assert features["reply_to_mismatch"] is True
    assert features["brand_domain_mismatch"] is True
    assert features["link_brand_domain_mismatch"] is True
    assert features["url_count"] == 1
    assert features["attachment_count"] == 1
    assert features["urgency_language"] is True


def test_phishing_module_emits_explainable_findings_and_requires_human_review():
    context = make_context()
    attributes, _ = analyse_url_features(
        "https://paypai.com/login/verify",
        ["paypal.com"],
    )
    event = make_event(EventType.PHISHING_URL, attributes, context=context)

    result = PhishingDetectionModule().analyse(event, context)

    codes = {finding.code for finding in result.findings}
    assert result.module == ModuleKey.PHISHING
    assert "PHISH_URL_BRAND_LOOKALIKE" in codes
    assert "PHISH_URL_CREDENTIAL_PATH" in codes
    # One lookalike-domain signal (35) plus two path terms (8) yields 43/100: medium.
    assert result.severity == Severity.MEDIUM
    assert result.priority_score == 43
    assert result.needs_human_review is True
    assert all(finding.evidence_refs for finding in result.findings)
    assert "not a verdict" in result.explanation


def test_email_module_detects_authentication_reply_to_and_link_signals():
    context = make_context()
    features = analyse_email_features(suspicious_email(), ["paypal.com"])
    event = make_event(EventType.PHISHING_EMAIL, features, context=context)

    result = PhishingDetectionModule().analyse(event, context)

    codes = {finding.code for finding in result.findings}
    assert "PHISH_EMAIL_SPF_FAIL" in codes
    assert "PHISH_EMAIL_DKIM_FAIL" in codes
    assert "PHISH_EMAIL_DMARC_FAIL" in codes
    assert "PHISH_EMAIL_REPLY_TO_MISMATCH" in codes
    assert "PHISH_EMAIL_BRAND_IMPERSONATION" in codes
    assert "PHISH_EMAIL_HAS_ATTACHMENTS" in codes
    assert result.severity == Severity.CRITICAL
    assert result.needs_human_review is True


def test_phishing_module_rejects_cross_tenant_context():
    owner = make_context("phishing-alpha")
    other = make_context("phishing-bravo")
    features, _ = analyse_url_features("https://paypai.com/", ["paypal.com"])
    event = make_event(EventType.PHISHING_URL, features, context=owner)

    with pytest.raises(TenantContextError):
        PhishingDetectionModule().analyse(event, other)


def test_analyst_can_analyse_but_only_tenant_admin_can_change_protected_domains():
    assert make_context(role=Role.ANALYST).allows(
        Permission.EVENT_ANALYSE
    )
    assert not make_context(role=Role.ANALYST).allows(
        Permission.PHISHING_POLICY_MANAGE
    )
    assert make_context(role=Role.TENANT_ADMIN).allows(
        Permission.PHISHING_POLICY_MANAGE
    )


@pytest.fixture
def phishing_api():
    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/phishing-test.db")
        store.initialize()
        store.create_tenant("phishing-institution-a", "Phishing Institution A")
        store.create_tenant("phishing-institution-b", "Phishing Institution B")
        alpha_admin = store.issue_credential(
            tenant_id="phishing-institution-a",
            actor_id="phishing-admin-a",
            role=Role.TENANT_ADMIN,
            label="phishing-test",
        )
        alpha_analyst = store.issue_credential(
            tenant_id="phishing-institution-a",
            actor_id="phishing-analyst-a",
            role=Role.ANALYST,
            label="phishing-test",
        )
        bravo_analyst = store.issue_credential(
            tenant_id="phishing-institution-b",
            actor_id="phishing-analyst-b",
            role=Role.ANALYST,
            label="phishing-test",
        )
        app.dependency_overrides[get_store] = lambda: store
        try:
            yield TestClient(app), store, alpha_admin, alpha_analyst, bravo_analyst
        finally:
            app.dependency_overrides.pop(get_store, None)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_api_adds_tenant_scoped_domain_and_analyses_url_without_storing_raw_url(phishing_api):
    client, store, alpha_admin, alpha_analyst, bravo_analyst = phishing_api
    added = client.post(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_admin),
        json={"domain": "PayPal.com"},
    )
    assert added.status_code == 201, added.text
    assert added.json()["item"]["domain"] == "paypal.com"

    response = client.post(
        "/api/v1/phishing/url/analyse",
        headers=auth(alpha_analyst),
        json={"url": "https://paypai.com/login/verify?secret=do-not-store"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["assessment"]["module"] == "phishing"
    assert any(
        item["code"] == "PHISH_URL_BRAND_LOOKALIKE"
        for item in body["assessment"]["findings"]
    )
    assert body["privacy"]["raw_url_stored"] is False
    assert body["privacy"]["url_fetched"] is False

    event = store.get_event("phishing-institution-a", body["event_id"])
    serialized = str(event)
    assert "paypai.com" not in serialized
    assert "do-not-store" not in serialized
    assert "secret=" not in serialized

    other_tenant = client.get(
        "/api/v1/phishing/protected-domains",
        headers=auth(bravo_analyst),
    )
    assert other_tenant.status_code == 200
    assert other_tenant.json()["items"] == []


def test_api_email_analysis_stores_only_derived_signals_not_raw_email(phishing_api):
    client, store, alpha_admin, alpha_analyst, _ = phishing_api
    client.post(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_admin),
        json={"domain": "paypal.com"},
    )
    raw_email = suspicious_email() + "\r\nX-Unique-Test-Body: must-never-be-stored\r\n"
    response = client.post(
        "/api/v1/phishing/email/analyse",
        headers=auth(alpha_analyst),
        json={"eml_content": raw_email},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["assessment"]["module"] == "phishing"
    assert body["parsed_signals"]["url_count"] == 1
    assert body["parsed_signals"]["attachment_count"] == 1
    assert body["privacy"]["raw_email_stored"] is False
    assert body["privacy"]["attachments_executed"] is False

    event = store.get_event("phishing-institution-a", body["event_id"])
    serialized = str(event)
    assert "PayPal Security" not in serialized
    assert "paypai.com" not in serialized
    assert "must-never-be-stored" not in serialized
    assert "JVBERi0" not in serialized


def test_generic_event_ingestion_rejects_raw_phishing_event_path(phishing_api):
    client, _, _, alpha_analyst, _ = phishing_api
    response = client.post(
        "/api/v1/events",
        headers=auth(alpha_analyst),
        json={
            "event_id": str(uuid4()),
            "event_type": "phishing.url",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "source": "untrusted-client",
            "attributes": {"url_length": 120, "https": True},
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "USE_PHISHING_ANALYSIS_ENDPOINT"


def test_analyst_cannot_add_protected_domain_and_other_tenant_cannot_read_assessment(phishing_api):
    client, _, _, alpha_analyst, bravo_analyst = phishing_api
    forbidden = client.post(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_analyst),
        json={"domain": "bank.example"},
    )
    assert forbidden.status_code == 403

    analysed = client.post(
        "/api/v1/phishing/url/analyse",
        headers=auth(alpha_analyst),
        json={"url": "http://127.0.0.1:8080/login"},
    )
    assert analysed.status_code == 202
    event_id = analysed.json()["event_id"]

    foreign = client.get(
        f"/api/v1/assessments/{event_id}/phishing",
        headers=auth(bravo_analyst),
    )
    assert foreign.status_code == 404

    own = client.get(
        f"/api/v1/assessments/{event_id}/phishing",
        headers=auth(alpha_analyst),
    )
    assert own.status_code == 200
    assert own.json()["module"] == "phishing"


def test_modules_endpoint_reports_phishing_enabled_for_new_evaluation_tenant(phishing_api):
    client, _, _, alpha_analyst, _ = phishing_api
    response = client.get("/api/v1/modules", headers=auth(alpha_analyst))
    assert response.status_code == 200
    item = next(module for module in response.json()["modules"] if module["key"] == "phishing")
    assert item["status"] == "enabled_for_evaluation"
    assert "url_structure_analysis_without_fetching" in item["capabilities"]


def test_protected_domains_are_normalised_deduplicated_and_removable(phishing_api):
    client, _, alpha_admin, alpha_analyst, _ = phishing_api
    first = client.post(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_admin),
        json={"domain": "EXAMPLE.com."},
    )
    duplicate = client.post(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_admin),
        json={"domain": "example.com"},
    )
    assert first.status_code == 201
    assert duplicate.status_code == 201
    listed = client.get("/api/v1/phishing/protected-domains", headers=auth(alpha_analyst))
    assert [item["domain"] for item in listed.json()["items"]] == ["example.com"]

    removed = client.delete(
        "/api/v1/phishing/protected-domains/example.com",
        headers=auth(alpha_admin),
    )
    assert removed.status_code == 200
    assert client.get(
        "/api/v1/phishing/protected-domains",
        headers=auth(alpha_analyst),
    ).json()["items"] == []
