"""
Unit tests for the post-deploy health verifier.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import respx

from src.config import HealthConfig, SmokeRoute
from src.health.verifier import HealthVerifier


def make_config(base_url="https://myapp.example.com"):
    return HealthConfig(
        production_url=base_url,
        health_endpoint="/health",
        smoke_test_routes=[
            SmokeRoute(path="/api/ping", expected_status=200),
            SmokeRoute(path="/api/version", expected_status=200),
        ],
        timeout_seconds=5,
        verify_ssl=False,
    )


@respx.mock
@pytest.mark.asyncio
async def test_all_healthy():
    config = make_config()
    respx.get("https://myapp.example.com/health").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/ping").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/version").mock(
        return_value=httpx.Response(200)
    )

    verifier = HealthVerifier(config)
    result = await verifier._run_once()

    assert result.healthy
    assert result.health_check_passed
    assert len(result.failed_routes) == 0


@respx.mock
@pytest.mark.asyncio
async def test_health_endpoint_down():
    config = make_config()
    respx.get("https://myapp.example.com/health").mock(
        return_value=httpx.Response(503)
    )
    respx.get("https://myapp.example.com/api/ping").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/version").mock(
        return_value=httpx.Response(200)
    )

    verifier = HealthVerifier(config)
    result = await verifier._run_once()

    assert not result.healthy
    assert not result.health_check_passed


@respx.mock
@pytest.mark.asyncio
async def test_smoke_route_fails():
    config = make_config()
    respx.get("https://myapp.example.com/health").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/ping").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://myapp.example.com/api/version").mock(
        return_value=httpx.Response(200)
    )

    verifier = HealthVerifier(config)
    result = await verifier._run_once()

    assert not result.healthy
    assert len(result.failed_routes) == 1
    assert result.failed_routes[0].path == "/api/ping"


@respx.mock
@pytest.mark.asyncio
async def test_fingerprint_health_failure():
    config = make_config()
    respx.get("https://myapp.example.com/health").mock(
        return_value=httpx.Response(503)
    )
    respx.get("https://myapp.example.com/api/ping").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/version").mock(
        return_value=httpx.Response(200)
    )

    verifier = HealthVerifier(config)
    result = await verifier._run_once()
    assert result.fingerprint() == "health_endpoint_failed"


@respx.mock
@pytest.mark.asyncio
async def test_fingerprint_smoke_failure():
    config = make_config()
    respx.get("https://myapp.example.com/health").mock(
        return_value=httpx.Response(200)
    )
    respx.get("https://myapp.example.com/api/ping").mock(
        return_value=httpx.Response(500)
    )
    respx.get("https://myapp.example.com/api/version").mock(
        return_value=httpx.Response(200)
    )

    verifier = HealthVerifier(config)
    result = await verifier._run_once()
    fp = result.fingerprint()
    assert "smoke_routes_failed" in fp
    assert "/api/ping" in fp
