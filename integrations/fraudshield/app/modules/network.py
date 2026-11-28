from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from app.core.events import EventType, TenantBoundEvent
from app.core.tenancy import Permission, TenantContext, TenantContextError, require_permission
from app.modules.base import DetectionFinding, DetectionResult, ModuleKey, Severity


DETECTOR_VERSION = "network-graph-0.1.0"


@dataclass(frozen=True, slots=True)
class GraphRelationship:
    source_node_id: str
    source_type: str
    target_node_id: str
    target_type: str
    relationship_type: str


def pseudonymous_node_id(tenant_id: str, node_type: str, opaque_reference: str) -> str:
    """Return a tenant-scoped, type-separated hash; never persist raw source references."""
    material = f"{tenant_id}|{node_type}|{opaque_reference}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _first_ref(attributes: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = attributes.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def extract_relationships(event: TenantBoundEvent) -> tuple[GraphRelationship, ...]:
    """Extract graph edges only from explicitly approved opaque-reference attributes."""
    if event.event.event_type not in {
        EventType.BANKING_TRANSACTION,
        EventType.BANKING_ACCOUNT_ACTIVITY,
        EventType.TELECOM_MOBILE_MONEY,
        EventType.TELECOM_SIM_CHANGE,
        EventType.TELECOM_OTP_ACTIVITY,
        EventType.TELECOM_TOP_UP,
    }:
        return ()

    attributes = event.event.attributes
    tenant_id = event.tenant_id
    source_ref = _first_ref(
        attributes,
        ("source_account_ref", "wallet_sender_ref"),
    ) or event.event.subject_ref
    source_type = (
        "wallet"
        if event.event.event_type == EventType.TELECOM_MOBILE_MONEY
        or attributes.get("wallet_sender_ref")
        else "account"
    )
    if not source_ref:
        return ()

    edges: list[GraphRelationship] = []

    destination_ref = _first_ref(
        attributes,
        ("destination_account_ref", "wallet_receiver_ref", "beneficiary_ref"),
    )
    if destination_ref:
        destination_type = "wallet" if source_type == "wallet" or attributes.get("wallet_receiver_ref") else "account"
        edges.append(GraphRelationship(
            source_node_id=pseudonymous_node_id(tenant_id, source_type, source_ref),
            source_type=source_type,
            target_node_id=pseudonymous_node_id(tenant_id, destination_type, destination_ref),
            target_type=destination_type,
            relationship_type="TRANSFER_TO",
        ))

    for key, node_type, relationship_type in (
        ("device_ref", "device", "USED_DEVICE"),
        ("session_ref", "session", "USED_SESSION"),
        ("agent_ref", "agent", "VIA_AGENT"),
        ("merchant_ref", "merchant", "PAID_MERCHANT"),
    ):
        reference = attributes.get(key)
        if isinstance(reference, str) and reference:
            edges.append(GraphRelationship(
                source_node_id=pseudonymous_node_id(tenant_id, source_type, source_ref),
                source_type=source_type,
                target_node_id=pseudonymous_node_id(tenant_id, node_type, reference),
                target_type=node_type,
                relationship_type=relationship_type,
            ))

    # A duplicate relationship can arise when two approved fields refer to the same entity.
    unique: dict[tuple[str, str, str], GraphRelationship] = {}
    for edge in edges:
        unique[(edge.source_node_id, edge.target_node_id, edge.relationship_type)] = edge
    return tuple(unique.values())


def _as_utc(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("graph edge timestamps must be timezone-aware")
    return parsed.astimezone(timezone.utc)


class NetworkGraphModule:
    """Tenant-isolated, explainable relationship analytics over pseudonymous graph edges.

    Results are investigation leads, not assertions of criminality or calibrated
    fraud probabilities. No money movement, account restriction or external action
    is performed by this module.
    """

    key = ModuleKey.NETWORK
    detector_version = DETECTOR_VERSION

    def __init__(
        self,
        *,
        fan_in_accounts: int = 3,
        fan_out_recipients: int = 3,
        shared_device_accounts: int = 3,
        pass_through_window_minutes: int = 30,
    ) -> None:
        if min(fan_in_accounts, fan_out_recipients, shared_device_accounts) < 2:
            raise ValueError("entity-count network thresholds must be at least two")
        if pass_through_window_minutes < 1:
            raise ValueError("pass_through_window_minutes must be positive")
        self.fan_in_accounts = fan_in_accounts
        self.fan_out_recipients = fan_out_recipients
        self.shared_device_accounts = shared_device_accounts
        self.pass_through_window_minutes = pass_through_window_minutes

    @staticmethod
    def _finding(
        *,
        code: str,
        severity: Severity,
        title: str,
        explanation: str,
        evidence: Sequence[dict[str, Any]],
    ) -> DetectionFinding:
        refs = tuple(
            f"event:{row['event_id']}"
            for row in evidence[-10:]
            if row.get("event_id")
        )
        return DetectionFinding(
            code=code,
            severity=severity,
            title=title,
            explanation=explanation,
            evidence_refs=refs,
        )

    def analyse(
        self,
        event: TenantBoundEvent,
        recent_edges: Sequence[dict[str, Any]],
        *,
        context: TenantContext,
    ) -> DetectionResult:
        trusted = require_permission(Permission.EVENT_ANALYSE, context)
        if event.tenant_id != trusted.tenant_id:
            raise TenantContextError("Event tenant does not match authenticated tenant context")

        current_time = event.event.occurred_at.astimezone(timezone.utc)
        current_event_id = str(event.event.event_id)
        current_edges = [
            row for row in recent_edges
            if row.get("event_id") == current_event_id
        ]
        findings: list[DetectionFinding] = []
        score = 0

        # Beneficiary fan-in: several independent source accounts pay one destination.
        for edge in current_edges:
            if edge.get("relationship_type") != "TRANSFER_TO":
                continue
            destination = edge["target_node_id"]
            window_start = current_time - timedelta(hours=24)
            incoming = [
                row for row in recent_edges
                if row.get("relationship_type") == "TRANSFER_TO"
                and row.get("target_node_id") == destination
                and window_start <= _as_utc(row["occurred_at"]) <= current_time
            ]
            source_accounts = {row["source_node_id"] for row in incoming}
            if len(source_accounts) >= self.fan_in_accounts:
                findings.append(self._finding(
                    code="NETWORK_BENEFICIARY_FAN_IN",
                    severity=Severity.HIGH if len(source_accounts) >= 5 else Severity.MEDIUM,
                    title="Multiple accounts pay the same beneficiary",
                    explanation=(
                        f"{len(source_accounts)} distinct source accounts sent transfers "
                        "to the same pseudonymous beneficiary within 24 hours. This may "
                        "represent a collection pattern; verify the beneficiary's legitimate "
                        "business context and the underlying transaction evidence."
                    ),
                    evidence=incoming,
                ))
                score += 35
                break

        # Account fan-out: one source sends to multiple distinct destinations quickly.
        for edge in current_edges:
            if edge.get("relationship_type") != "TRANSFER_TO":
                continue
            source = edge["source_node_id"]
            window_start = current_time - timedelta(hours=1)
            outgoing = [
                row for row in recent_edges
                if row.get("relationship_type") == "TRANSFER_TO"
                and row.get("source_node_id") == source
                and window_start <= _as_utc(row["occurred_at"]) <= current_time
            ]
            destinations = {row["target_node_id"] for row in outgoing}
            if len(destinations) >= self.fan_out_recipients:
                findings.append(self._finding(
                    code="NETWORK_ACCOUNT_FAN_OUT",
                    severity=Severity.MEDIUM,
                    title="One account sends to several beneficiaries",
                    explanation=(
                        f"One pseudonymous source account sent transfers to "
                        f"{len(destinations)} distinct destinations within one hour. "
                        "Review whether this matches the account's normal operating pattern."
                    ),
                    evidence=outgoing,
                ))
                score += 25
                break

        # Shared device: a single device reference appears across multiple accounts.
        for edge in current_edges:
            if edge.get("relationship_type") != "USED_DEVICE":
                continue
            device = edge["target_node_id"]
            window_start = current_time - timedelta(days=30)
            device_links = [
                row for row in recent_edges
                if row.get("relationship_type") == "USED_DEVICE"
                and row.get("target_node_id") == device
                and window_start <= _as_utc(row["occurred_at"]) <= current_time
            ]
            accounts = {row["source_node_id"] for row in device_links}
            if len(accounts) >= self.shared_device_accounts:
                findings.append(self._finding(
                    code="NETWORK_SHARED_DEVICE_CLUSTER",
                    severity=Severity.MEDIUM,
                    title="One device is linked to multiple accounts",
                    explanation=(
                        f"The same pseudonymous device reference was associated with "
                        f"{len(accounts)} accounts within 30 days. Shared household, agent "
                        "or business devices can be legitimate; investigate the context "
                        "before escalation."
                    ),
                    evidence=device_links,
                ))
                score += 30
                break

        # Rapid pass-through: a destination receives funds shortly before sending funds onward.
        for edge in current_edges:
            if edge.get("relationship_type") != "TRANSFER_TO":
                continue
            middle_account = edge["source_node_id"]
            lower_bound = current_time - timedelta(minutes=self.pass_through_window_minutes)
            inbound = [
                row for row in recent_edges
                if row.get("relationship_type") == "TRANSFER_TO"
                and row.get("target_node_id") == middle_account
                and row.get("source_node_id") != middle_account
                and lower_bound <= _as_utc(row["occurred_at"]) < current_time
            ]
            if inbound:
                evidence = inbound + [edge]
                findings.append(self._finding(
                    code="NETWORK_RAPID_PASS_THROUGH",
                    severity=Severity.LOW,
                    title="Funds moved onward shortly after receipt",
                    explanation=(
                        "The source account received a transfer and then sent funds onward "
                        f"within {self.pass_through_window_minutes} minutes. This can occur "
                        "in legitimate payments; confirm timing, amounts, counterparties "
                        "and the customer's expected activity."
                    ),
                    evidence=evidence,
                ))
                score += 15
                break

        score = min(score, 100)
        severity = (
            Severity.CRITICAL if score >= 90 else
            Severity.HIGH if score >= 65 else
            Severity.MEDIUM if score >= 35 else
            Severity.LOW if score > 0 else
            Severity.INFO
        )
        explanation = (
            f"Network graph rules {self.detector_version} assigned an operational "
            f"priority score of {score}/100 ({severity.value}). The graph contains only "
            "tenant-scoped pseudonymous references. Findings are investigative leads, "
            "not evidence that an account holder committed fraud."
        )
        return DetectionResult(
            module=self.key,
            event_id=current_event_id,
            detector_version=self.detector_version,
            priority_score=score,
            severity=severity,
            findings=tuple(findings),
            explanation=explanation,
            needs_human_review=True,
        )
