"""Small asynchronous client for Cloudflare Turnstile Siteverify."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import httpx

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN_LENGTH = 2048


class TurnstileError(Exception):
    """Base class for Turnstile verification failures."""


class TurnstileUnavailable(TurnstileError):
    """Verification could not be performed; callers should fail closed as unavailable."""


class TurnstileMissingSecret(TurnstileUnavailable):
    """The server-side secret was not configured or supplied."""


class TurnstileNetworkError(TurnstileUnavailable):
    """The provider could not be reached."""


class TurnstileHTTPError(TurnstileUnavailable):
    """The provider returned a non-success HTTP status."""


class TurnstileMalformedResponse(TurnstileUnavailable):
    """The provider response was not a valid Siteverify object."""


class TurnstileRejected(TurnstileError):
    """The provider rejected the challenge or configured claims did not match."""


def _expected_values(value: str | Iterable[str] | None) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return (value,)
    return tuple(value)


async def verify_turnstile(
    *,
    secret: str | None,
    token: str | None,
    remoteip: str | None = None,
    expected_hostname: str | Iterable[str] | None = None,
    expected_action: str | None = None,
    client: Any | None = None,
) -> bool:
    """Verify a browser token; ``remoteip`` must already be trusted by the caller.

    An injected async client is not closed by this function. Otherwise, a short-lived
    ``httpx.AsyncClient`` is created and closed here. No retry is attempted.
    """
    if not isinstance(secret, str) or not secret.strip():
        raise TurnstileMissingSecret("Turnstile server secret is unavailable")
    if not isinstance(token, str) or not token:
        raise TurnstileUnavailable("Turnstile token is unavailable")
    if len(token) > MAX_TOKEN_LENGTH:
        raise TurnstileUnavailable("Turnstile token exceeds the allowed length")

    owned_client = client is None
    http_client = client or httpx.AsyncClient()
    payload = {"secret": secret, "response": token}
    if remoteip is not None:
        payload["remoteip"] = remoteip

    try:
        try:
            response = await http_client.post(SITEVERIFY_URL, data=payload)
        except Exception as exc:
            # Keep exception details out of the public error: transport exceptions may
            # contain request data or provider-controlled text.
            raise TurnstileNetworkError("Turnstile provider is unavailable") from None

        if not 200 <= response.status_code < 300:
            raise TurnstileHTTPError("Turnstile provider returned an HTTP error")
        try:
            body = response.json()
        except Exception:
            raise TurnstileMalformedResponse("Turnstile provider returned malformed JSON") from None
        if not isinstance(body, dict) or not isinstance(body.get("success"), bool):
            raise TurnstileMalformedResponse("Turnstile provider returned a malformed response")
        if body["success"] is not True:
            raise TurnstileRejected("Turnstile challenge was rejected")

        hostnames = _expected_values(expected_hostname)
        if hostnames is not None and body.get("hostname") not in hostnames:
            raise TurnstileRejected("Turnstile hostname did not match")
        if expected_action is not None and body.get("action") != expected_action:
            raise TurnstileRejected("Turnstile action did not match")
        return True
    finally:
        if owned_client:
            await http_client.aclose()
