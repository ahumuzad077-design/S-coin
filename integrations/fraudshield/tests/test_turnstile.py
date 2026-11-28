from __future__ import annotations

import asyncio

import httpx
import pytest

from app.security.turnstile import (
    SITEVERIFY_URL,
    TurnstileHTTPError,
    TurnstileMalformedResponse,
    TurnstileMissingSecret,
    TurnstileNetworkError,
    TurnstileRejected,
    TurnstileUnavailable,
    verify_turnstile,
)


SECRET = "server-secret-never-echo"
TOKEN = "browser-token-never-echo"


def run(coro):
    return asyncio.run(coro)


def make_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_success_requires_configured_hostname_and_action_and_posts_only_expected_fields():
    def handler(request: httpx.Request):
        assert str(request.url) == SITEVERIFY_URL
        assert request.method == "POST"
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        assert set(request.read().decode().split("&")) == {
            "secret=server-secret-never-echo",
            "response=browser-token-never-echo",
            "remoteip=203.0.113.4",
        }
        return httpx.Response(200, json={"success": True, "hostname": "login.example.com", "action": "signup"})

    async def scenario():
        async with make_client(handler) as client:
            assert await verify_turnstile(
                secret=SECRET,
                token=TOKEN,
                remoteip="203.0.113.4",
                expected_hostname=("login.example.com", "www.example.com"),
                expected_action="signup",
                client=client,
            ) is True

    run(scenario())


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"secret": None, "token": TOKEN}, TurnstileMissingSecret),
        ({"secret": SECRET, "token": None}, TurnstileUnavailable),
        ({"secret": SECRET, "token": ""}, TurnstileUnavailable),
        ({"secret": SECRET, "token": "x" * 2049}, TurnstileUnavailable),
    ],
)
def test_missing_or_oversized_input_is_unavailable_without_echo(kwargs, error):
    async def scenario():
        with pytest.raises(error) as caught:
            await verify_turnstile(**kwargs)
        assert SECRET not in str(caught.value)
        assert TOKEN not in str(caught.value)

    run(scenario())


@pytest.mark.parametrize(
    ("body", "hostname", "action"),
    [
        ({"success": False, "error-codes": ["invalid-input-response"]}, None, None),
        ({"success": True, "hostname": "other.example", "action": "signup"}, "login.example.com", "signup"),
        ({"success": True, "hostname": "login.example.com", "action": "signin"}, "login.example.com", "signup"),
    ],
)
def test_provider_rejection_or_claim_mismatch_is_rejected(body, hostname, action):
    async def scenario():
        async with make_client(lambda request: httpx.Response(200, json=body)) as client:
            with pytest.raises(TurnstileRejected) as caught:
                await verify_turnstile(
                    secret=SECRET,
                    token=TOKEN,
                    expected_hostname=hostname,
                    expected_action=action,
                    client=client,
                )
            assert SECRET not in str(caught.value)
            assert TOKEN not in str(caught.value)

    run(scenario())


def test_network_error_is_unavailable_and_does_not_echo_exception_details():
    def handler(request):
        raise httpx.ConnectError(f"failed for {SECRET} {TOKEN}", request=request)

    async def scenario():
        async with make_client(handler) as client:
            with pytest.raises(TurnstileNetworkError) as caught:
                await verify_turnstile(secret=SECRET, token=TOKEN, client=client)
            assert SECRET not in str(caught.value)
            assert TOKEN not in str(caught.value)

    run(scenario())


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(503, text=f"provider body {SECRET} {TOKEN}"), TurnstileHTTPError),
        (httpx.Response(200, text=f"not-json {SECRET} {TOKEN}"), TurnstileMalformedResponse),
        (httpx.Response(200, json=["not", "an", "object"]), TurnstileMalformedResponse),
        (httpx.Response(200, json={"success": "true"}), TurnstileMalformedResponse),
    ],
)
def test_http_and_malformed_responses_are_unavailable_and_redacted(response, error):
    async def scenario():
        async with make_client(lambda request: response) as client:
            with pytest.raises(error) as caught:
                await verify_turnstile(secret=SECRET, token=TOKEN, client=client)
            assert SECRET not in str(caught.value)
            assert TOKEN not in str(caught.value)

    run(scenario())
