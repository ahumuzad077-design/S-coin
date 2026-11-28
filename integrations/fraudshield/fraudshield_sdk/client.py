from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx


CONNECTOR_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
OPAQUE_REFERENCE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9._:-]{7,127}$")
SIGNATURE_SCHEME = "v1="
MAX_REQUEST_BYTES = 32 * 1024

BANK_EVENT_ATTRIBUTES: dict[str, frozenset[str]] = {
    "banking.transaction": frozenset({
        "amount_minor", "currency", "channel", "new_beneficiary", "velocity",
        "velocity_1h", "device_shared", "geo_mismatch", "merchant_category",
        "merchant_country", "beneficiary_age_hours", "source_account_ref",
        "destination_account_ref", "beneficiary_ref", "device_ref", "session_ref",
        "agent_ref", "merchant_ref",
    }),
    "banking.account_activity": frozenset({
        "login_failed_count", "new_device", "geo_mismatch", "password_reset_age_hours",
        "session_age_seconds", "mfa_result", "privileged_action", "device_ref",
        "session_ref",
    }),
}
OPAQUE_REFERENCE_FIELDS = frozenset({
    "source_account_ref", "destination_account_ref", "beneficiary_ref",
    "device_ref", "session_ref", "agent_ref", "merchant_ref",
})


class GatewayError(RuntimeError):
    """Base error for a request to the FraudShield gateway."""


class GatewayHTTPError(GatewayError):
    """A non-success HTTP response from the gateway, without echoing request data."""

    def __init__(self, status_code: int, error_code: str | None = None) -> None:
        self.status_code = status_code
        self.error_code = error_code
        detail = f"Gateway returned HTTP {status_code}"
        if error_code:
            detail += f" ({error_code})"
        super().__init__(detail)


class GatewayProtocolError(GatewayError):
    """The gateway returned a success response that did not match the SDK contract."""


class GatewayTransportError(GatewayError):
    """The gateway could not be reached after the configured retry attempts."""


@dataclass(frozen=True, slots=True)
class GatewayResult:
    event_id: str
    status: str
    http_status: int
    round_trip_ms: float
    processing_ms: float | None
    latency_budget_status: str | None
    data: Mapping[str, Any]



@dataclass(frozen=True, slots=True)
class GatewayBatchResult:
    event_ids: tuple[str, ...]
    status: str
    http_status: int
    round_trip_ms: float
    processing_ms: float | None
    latency_budget_status: str | None
    data: Mapping[str, Any]


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url is required")
    parsed = urlsplit(base_url.strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ValueError("base_url must be an absolute HTTP(S) origin")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain credentials, query parameters or fragments")
    if parsed.path not in {"", "/"}:
        raise ValueError("base_url must be an origin without a path prefix")
    if parsed.scheme != "https" and parsed.hostname not in {
        "localhost", "127.0.0.1", "::1"
    }:
        raise ValueError("HTTPS is required except for local development hosts")
    return f"{parsed.scheme}://{parsed.netloc}"


def _validate_event(event: Mapping[str, Any]) -> tuple[str, bytes]:
    if not isinstance(event, Mapping):
        raise TypeError("event must be a mapping")
    data = dict(event)
    allowed_root = {
        "event_id", "event_type", "occurred_at", "subject_ref",
        "correlation_id", "attributes",
    }
    extra = set(data) - allowed_root
    missing = {"event_id", "event_type", "occurred_at"} - set(data)
    if extra:
        raise ValueError("event contains unsupported root fields: " + ", ".join(sorted(extra)))
    if missing:
        raise ValueError("event is missing required fields: " + ", ".join(sorted(missing)))

    event_id = data["event_id"]
    if not isinstance(event_id, str):
        raise ValueError("event_id must be a UUID string")
    try:
        UUID(event_id)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("event_id must be a UUID string") from None

    event_type = data["event_type"]
    if not isinstance(event_type, str) or event_type not in BANK_EVENT_ATTRIBUTES:
        raise ValueError("event_type must be an enabled banking event type")

    occurred_at = data["occurred_at"]
    if not isinstance(occurred_at, str):
        raise ValueError("occurred_at must be a timezone-aware ISO 8601 string")
    try:
        parsed_time = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("occurred_at must be a timezone-aware ISO 8601 string") from None
    if parsed_time.tzinfo is None or parsed_time.utcoffset() is None:
        raise ValueError("occurred_at must include a timezone")

    subject_ref = data.get("subject_ref")
    if subject_ref is not None and (
        not isinstance(subject_ref, str)
        or not OPAQUE_REFERENCE_PATTERN.fullmatch(subject_ref)
    ):
        raise ValueError("subject_ref must be an opaque token-style reference")

    correlation_id = data.get("correlation_id")
    if correlation_id is not None:
        if not isinstance(correlation_id, str):
            raise ValueError("correlation_id must be a UUID string")
        try:
            UUID(correlation_id)
        except ValueError:
            raise ValueError("correlation_id must be a UUID string") from None

    attributes = data.get("attributes", {})
    if not isinstance(attributes, Mapping):
        raise ValueError("attributes must be an object")
    if len(attributes) > 40:
        raise ValueError("attributes may contain at most 40 entries")
    if any(not isinstance(name, str) or not name or len(name) > 80 for name in attributes):
        raise ValueError("attribute names must be non-empty strings of at most 80 characters")
    unsupported = set(attributes) - BANK_EVENT_ATTRIBUTES[event_type]
    if unsupported:
        raise ValueError("attributes are not enabled for this event type: " + ", ".join(sorted(unsupported)))

    for name, value in attributes.items():
        if value is not None and type(value) not in {str, int, float, bool}:
            raise ValueError("event attributes must use scalar values only")
        if isinstance(value, str) and len(value) > 512:
            raise ValueError("string attribute values may not exceed 512 characters")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite numeric attribute values are not permitted")
        if name in OPAQUE_REFERENCE_FIELDS and (
            not isinstance(value, str) or not OPAQUE_REFERENCE_PATTERN.fullmatch(value)
        ):
            raise ValueError(f"{name} must be an opaque token-style reference")

    try:
        body = json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise ValueError("event cannot be serialised as strict JSON") from None
    if not body or len(body) > MAX_REQUEST_BYTES:
        raise ValueError("event body must be between 1 byte and 32 KiB")
    return event_id, body


def _signing_bytes(
    *, method: str, path: str, timestamp: str, nonce: str, body: bytes
) -> bytes:
    prefix = (
        method.upper().encode("utf-8") + b"\n"
        + path.encode("utf-8") + b"\n"
        + timestamp.encode("ascii") + b"\n"
        + nonce.encode("ascii") + b"\n"
    )
    return prefix + body


class GatewayClient:
    """Synchronous signed client for the evaluation Bank Integration Gateway.

    Retries preserve the event ID and exact JSON body but always generate a new
    timestamp and nonce. The server therefore applies its existing event-ID
    idempotency rule without accepting a replayed request nonce.
    """

    _RETRYABLE_STATUS = frozenset({408, 425, 500, 502, 503, 504})

    def __init__(
        self,
        *,
        base_url: str,
        connector_id: str,
        secret: str,
        timeout_seconds: float = 5.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.25,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        nonce_factory: Callable[[], str] = lambda: secrets.token_urlsafe(24),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
            raise ValueError("connector_id must use lowercase letters, numbers and hyphens")
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise ValueError("connector secret must contain at least 32 UTF-8 bytes")
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise ValueError("timeout_seconds must be greater than 0 and at most 60")
        if type(max_retries) is not int or not 0 <= max_retries <= 5:
            raise ValueError("max_retries must be an integer from 0 to 5")
        if backoff_seconds < 0 or backoff_seconds > 5:
            raise ValueError("backoff_seconds must be between 0 and 5")

        self.connector_id = connector_id
        self._secret = secret
        self._path = f"/api/v1/gateway/{connector_id}/events"
        self._batch_path = f"/api/v1/gateway/{connector_id}/events/batch"
        self._clock = clock
        self._nonce_factory = nonce_factory
        self._sleep = sleep_fn
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._http = httpx.Client(
            base_url=_validate_base_url(base_url),
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GatewayClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()



    def submit_batch(self, events: Sequence[Mapping[str, Any]]) -> GatewayBatchResult:
        """Submit 1–25 minimised bank events in one signed, idempotent batch.

        The exact body and event IDs are preserved across retries; each retry
        receives a fresh HMAC nonce and timestamp. One batch counts as one
        gateway quota request, while every contained event is stored/audited
        independently inside the same database transaction.
        """
        if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
            raise TypeError("events must be a sequence of bank event mappings")
        if not 1 <= len(events) <= 25:
            raise ValueError("a batch must contain between 1 and 25 events")

        event_ids: list[str] = []
        payload_events: list[dict[str, Any]] = []
        for event in events:
            event_id, event_body = _validate_event(event)
            if event_id in event_ids:
                raise ValueError("a batch must not contain duplicate event_id values")
            event_ids.append(event_id)
            payload_events.append(json.loads(event_body.decode("utf-8")))

        try:
            body = json.dumps(
                {"events": payload_events},
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError):
            raise ValueError("batch cannot be serialised as strict JSON") from None
        if len(body) > MAX_REQUEST_BYTES:
            raise ValueError("batch body exceeds the 32 KiB gateway limit")

        for attempt in range(self._max_retries + 1):
            timestamp = str(int(self._clock()))
            nonce = self._nonce_factory()
            if not isinstance(nonce, str) or not NONCE_PATTERN.fullmatch(nonce):
                raise GatewayError("nonce_factory returned a nonce outside the gateway format")
            signature = hmac.new(
                self._secret.encode("utf-8"),
                _signing_bytes(
                    method="POST", path=self._batch_path, timestamp=timestamp,
                    nonce=nonce, body=body,
                ),
                hashlib.sha256,
            ).hexdigest()
            headers = {
                "Content-Type": "application/json",
                "X-FraudShield-Timestamp": timestamp,
                "X-FraudShield-Nonce": nonce,
                "X-FraudShield-Signature": SIGNATURE_SCHEME + signature,
            }

            started = time.perf_counter()
            try:
                response = self._http.post(
                    self._batch_path, content=body, headers=headers
                )
            except httpx.TransportError:
                if attempt >= self._max_retries:
                    raise GatewayTransportError(
                        "Gateway transport failed after the configured retry attempts"
                    ) from None
                self._sleep(min(self._backoff_seconds * (2 ** attempt), 5.0))
                continue

            round_trip_ms = round((time.perf_counter() - started) * 1000, 3)
            if response.status_code in self._RETRYABLE_STATUS and attempt < self._max_retries:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    delay = min(max(float(retry_after), 0.0), 5.0)
                except ValueError:
                    delay = min(self._backoff_seconds * (2 ** attempt), 5.0)
                self._sleep(delay)
                continue

            if response.status_code not in {200, 202}:
                error_code = None
                try:
                    payload = response.json()
                    detail = payload.get("detail") if isinstance(payload, dict) else None
                    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
                        error_code = detail["code"]
                except (ValueError, json.JSONDecodeError):
                    pass
                raise GatewayHTTPError(response.status_code, error_code)

            try:
                result = response.json()
            except (ValueError, json.JSONDecodeError):
                raise GatewayProtocolError("Gateway batch success response was not valid JSON") from None
            if not isinstance(result, dict):
                raise GatewayProtocolError("Gateway batch success response was not a JSON object")
            status = result.get("status")
            items = result.get("results")
            if status not in {"accepted", "duplicate"} or not isinstance(items, list):
                raise GatewayProtocolError("Gateway batch response did not match the batch contract")
            if len(items) != len(event_ids):
                raise GatewayProtocolError("Gateway batch response returned the wrong number of events")
            returned_ids = tuple(
                item.get("event_id") if isinstance(item, dict) else None
                for item in items
            )
            if returned_ids != tuple(event_ids):
                raise GatewayProtocolError("Gateway batch response did not match submitted event order")
            if any(
                not isinstance(item, dict) or item.get("status") not in {"accepted", "duplicate"}
                for item in items
            ):
                raise GatewayProtocolError("Gateway batch response contained an invalid event status")
            accepted_count = sum(1 for item in items if item["status"] == "accepted")
            expected_http_status = 202 if accepted_count else 200
            if response.status_code != expected_http_status:
                raise GatewayProtocolError("Gateway batch HTTP status and event statuses were inconsistent")
            if (status == "accepted") != (accepted_count > 0):
                raise GatewayProtocolError("Gateway batch summary status was inconsistent")

            processing_ms = result.get("processing_ms")
            if processing_ms is not None:
                if (
                    type(processing_ms) not in {int, float}
                    or not math.isfinite(processing_ms)
                    or processing_ms < 0
                ):
                    raise GatewayProtocolError("Gateway returned an invalid processing-time value")
                processing_ms = float(processing_ms)
            latency_status = result.get("latency_budget_status")
            if latency_status is not None and latency_status not in {"met", "exceeded"}:
                raise GatewayProtocolError("Gateway returned an invalid latency budget status")
            return GatewayBatchResult(
                event_ids=tuple(event_ids),
                status=status,
                http_status=response.status_code,
                round_trip_ms=round_trip_ms,
                processing_ms=processing_ms,
                latency_budget_status=latency_status,
                data=result,
            )

        raise GatewayError("Gateway batch request did not complete")
    def submit_event(self, event: Mapping[str, Any]) -> GatewayResult:
        event_id, body = _validate_event(event)
        last_transport_error: httpx.TransportError | None = None

        for attempt in range(self._max_retries + 1):
            timestamp = str(int(self._clock()))
            nonce = self._nonce_factory()
            if not isinstance(nonce, str) or not NONCE_PATTERN.fullmatch(nonce):
                raise GatewayError("nonce_factory returned a nonce outside the gateway format")
            signature = hmac.new(
                self._secret.encode("utf-8"),
                _signing_bytes(
                    method="POST", path=self._path, timestamp=timestamp,
                    nonce=nonce, body=body,
                ),
                hashlib.sha256,
            ).hexdigest()
            headers = {
                "Content-Type": "application/json",
                "X-FraudShield-Timestamp": timestamp,
                "X-FraudShield-Nonce": nonce,
                "X-FraudShield-Signature": SIGNATURE_SCHEME + signature,
            }

            started = time.perf_counter()
            try:
                response = self._http.post(self._path, content=body, headers=headers)
            except httpx.TransportError as exc:
                last_transport_error = exc
                if attempt >= self._max_retries:
                    raise GatewayTransportError(
                        "Gateway transport failed after the configured retry attempts"
                    ) from None
                self._sleep(min(self._backoff_seconds * (2 ** attempt), 5.0))
                continue

            round_trip_ms = round((time.perf_counter() - started) * 1000, 3)
            if response.status_code in self._RETRYABLE_STATUS and attempt < self._max_retries:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    delay = min(max(float(retry_after), 0.0), 5.0)
                except ValueError:
                    delay = min(self._backoff_seconds * (2 ** attempt), 5.0)
                self._sleep(delay)
                continue

            if response.status_code not in {200, 202}:
                error_code = None
                try:
                    payload = response.json()
                    detail = payload.get("detail") if isinstance(payload, dict) else None
                    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
                        error_code = detail["code"]
                except (ValueError, json.JSONDecodeError):
                    pass
                raise GatewayHTTPError(response.status_code, error_code)

            try:
                result = response.json()
            except (ValueError, json.JSONDecodeError):
                raise GatewayProtocolError("Gateway success response was not valid JSON") from None
            if not isinstance(result, dict):
                raise GatewayProtocolError("Gateway success response was not a JSON object")
            if result.get("event_id") != event_id or result.get("status") not in ("accepted", "duplicate"):
                raise GatewayProtocolError("Gateway success response did not match the submitted event")
            if (response.status_code == 202 and result["status"] != "accepted") or (
                response.status_code == 200 and result["status"] != "duplicate"
            ):
                raise GatewayProtocolError("Gateway HTTP status and event status were inconsistent")

            processing_ms = result.get("processing_ms")
            if processing_ms is not None:
                if type(processing_ms) not in {int, float} or not math.isfinite(processing_ms) or processing_ms < 0:
                    raise GatewayProtocolError("Gateway returned an invalid processing-time value")
                processing_ms = float(processing_ms)
            latency_status = result.get("latency_budget_status")
            if latency_status is not None and latency_status not in ("met", "exceeded"):
                raise GatewayProtocolError("Gateway returned an invalid latency budget status")
            return GatewayResult(
                event_id=event_id,
                status=result["status"],
                http_status=response.status_code,
                round_trip_ms=round_trip_ms,
                processing_ms=processing_ms,
                latency_budget_status=latency_status,
                data=result,
            )

        # The loop always returns or raises, but this guard keeps static analysers
        # aware that a response is not optional.
        if last_transport_error is not None:
            raise GatewayTransportError("Gateway transport failed") from None
        raise GatewayError("Gateway request did not complete")
