"""Fail-closed boundary for explicitly supplied bank feed adapters.

This module intentionally implements no transport and no ISO 8583 parser.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Protocol

from pydantic import ValidationError

from app.core.events import EventInput

ConnectionType = Literal["rest_api", "soap", "message_queue", "secure_file", "private_link"]
SourceEnvironment = Literal["sandbox", "production"]
MAX_MESSAGE_BYTES = 1024 * 1024


class AdapterNotConfigured(RuntimeError):
    """No explicitly registered implementation exists for the approved profile."""


class InvalidBankProfile(ValueError):
    """A bank integration profile is incomplete or not eligible for use."""


class InvalidBankMessage(ValueError):
    """The input message could not safely be normalized."""


@dataclass(frozen=True, slots=True)
class BankIntegrationProfile:
    integration_id: str
    tenant_id: str
    connection_type: ConnectionType
    core_banking_platform: str
    core_banking_version: str
    source_environment: SourceEnvironment
    iso8583_version: str
    iso8583_profile: str
    configured: bool = False

    def validate(self) -> None:
        if not self.integration_id or not self.integration_id.strip():
            raise InvalidBankProfile("Bank integration profile is incomplete.")
        if not self.iso8583_version or not self.iso8583_version.strip() or not self.iso8583_profile or not self.iso8583_profile.strip():
            raise InvalidBankProfile("Bank integration profile is incomplete.")
        if not self.tenant_id or not self.tenant_id.strip():
            raise InvalidBankProfile("Bank integration profile is incomplete.")
        if self.connection_type not in ("rest_api", "soap", "message_queue", "secure_file", "private_link"):
            raise InvalidBankProfile("Bank integration profile is invalid.")
        if self.source_environment not in ("sandbox", "production"):
            raise InvalidBankProfile("Bank integration profile is invalid.")


class BankFeedAdapter(Protocol):
    def parse_message(self, profile: BankIntegrationProfile, message: bytes) -> EventInput: ...


MappingFunction = Callable[[bytes], dict[str, object] | EventInput]


def normalize_message(profile: BankIntegrationProfile, message: bytes, mapping: MappingFunction | None) -> EventInput:
    """Normalize using a mandatory caller mapping and trusted profile-derived source."""
    try:
        profile.validate()
    except InvalidBankProfile:
        raise
    if not profile.configured:
        raise AdapterNotConfigured("Bank integration is not configured.")
    if mapping is None:
        raise InvalidBankMessage("A bank message mapping is required.")
    if not isinstance(message, bytes):
        raise InvalidBankMessage("Bank message is invalid.")
    if len(message) > MAX_MESSAGE_BYTES:
        raise InvalidBankMessage("Bank message exceeds the permitted size.")
    try:
        mapped = mapping(message)
        if isinstance(mapped, EventInput):
            data = mapped.model_dump()
        elif isinstance(mapped, dict):
            data = dict(mapped)
        else:
            raise InvalidBankMessage("Bank message could not be normalized.")
        # EventInput intentionally contains no tenant_id. Discard untrusted source
        # and tenant claims and bind source from server-side profile context.
        data.pop("tenant_id", None)
        data["source"] = "bank." + profile.connection_type
        return EventInput.model_validate(data)
    except InvalidBankMessage:
        raise
    except (ValidationError, ValueError, TypeError, KeyError):
        # Never attach validation details or input-derived values to exceptions.
        raise InvalidBankMessage("Bank message could not be normalized.") from None


class BankAdapterRegistry:
    """Explicit exact-profile registry; never constructs or discovers transports."""
    def __init__(self) -> None:
        self._adapters: dict[tuple[str, str, str, str, str, str, str, str, bool], BankFeedAdapter] = {}

    @staticmethod
    def _key(profile: BankIntegrationProfile) -> tuple[str, str, str, str, str, str, str, str, bool]:
        return (profile.integration_id, profile.tenant_id, profile.connection_type,
                profile.core_banking_platform, profile.core_banking_version,
                profile.source_environment, profile.iso8583_version,
                profile.iso8583_profile, profile.configured)

    def register(self, profile: BankIntegrationProfile, adapter: BankFeedAdapter) -> None:
        profile.validate()
        if not profile.configured:
            raise AdapterNotConfigured("Bank integration is not configured.")
        self._adapters[self._key(profile)] = adapter

    def get(self, profile: BankIntegrationProfile) -> BankFeedAdapter | None:
        profile.validate()
        if not profile.configured:
            return None
        return self._adapters.get(self._key(profile))

    def parse_message(self, profile: BankIntegrationProfile, message: bytes) -> EventInput:
        adapter = self.get(profile)
        if adapter is None:
            raise AdapterNotConfigured("No bank adapter is registered for this profile.")
        if not isinstance(message, bytes):
            raise InvalidBankMessage("Bank message is invalid.")
        if len(message) > MAX_MESSAGE_BYTES:
            raise InvalidBankMessage("Bank message exceeds the permitted size.")
        try:
            result = adapter.parse_message(profile, message)
            if not isinstance(result, EventInput):
                raise InvalidBankMessage("Bank message could not be normalized.")
            # Revalidate and enforce server-derived source even for custom adapters.
            payload = result.model_dump()
            payload["source"] = "bank." + profile.connection_type
            return EventInput.model_validate(payload)
        except InvalidBankMessage:
            raise
        except (ValidationError, ValueError, TypeError, KeyError):
            raise InvalidBankMessage("Bank message could not be normalized.") from None
