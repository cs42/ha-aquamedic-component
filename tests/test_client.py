"""Tests for client.py."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.aquamedic.client import (
    API_MODE_AEP,
    API_MODE_LEGACY,
    AquaMedicAuthError,
    AquaMedicClient,
    AquaMedicConnectionError,
)
from custom_components.aquamedic.const import (
    GIZWITS_APP_KEY,
    GIZWITS_LEGACY_APP_ID,
)

from tests.conftest import MOCK_DID, MOCK_PASSWORD, MOCK_TOKEN, MOCK_USERNAME

MOCK_AEP_LOGIN = {
    "code": 200,
    "data": {
        "uid": "uid123",
        "jwtAuthenticationDto": {"token": MOCK_TOKEN},
        "refreshToken": "refresh-abc",
        "createdAt": 1700000000,
        "expiredAt": 1700086400,
    },
}


def _make_response(status: int, body: dict):
    """Build a fake aiohttp response as an async context manager."""
    resp = MagicMock()
    resp.status = status
    resp.text = AsyncMock(return_value=json.dumps(body))
    resp.json = AsyncMock(return_value=body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.fixture
def session():
    return MagicMock(spec=aiohttp.ClientSession)


@pytest.fixture
def client(session):
    return AquaMedicClient(session, MOCK_USERNAME, MOCK_PASSWORD, region="eu")


@pytest.fixture
def legacy_client(client):
    """Client forced into legacy mode (Open API)."""
    client._api_mode = API_MODE_LEGACY
    client._token = MOCK_TOKEN
    return client


# ── Headers ───────────────────────────────────────────────────────────────────

def test_aep_headers(client):
    client._jwt = MOCK_TOKEN
    h = client._aep_headers()
    assert h["X-Gizwits-Application-Id"] == GIZWITS_APP_KEY
    assert h["Authorization"] == MOCK_TOKEN
    assert h["Version"] == "1.0"


def test_legacy_headers_no_token(client):
    h = client._legacy_headers(authenticated=False)
    assert h["X-Gizwits-Application-Id"] == GIZWITS_LEGACY_APP_ID
    assert "X-Gizwits-User-token" not in h


def test_legacy_headers_with_token(legacy_client):
    h = legacy_client._legacy_headers(authenticated=True)
    assert h["X-Gizwits-User-token"] == MOCK_TOKEN


def test_gateway_headers(client):
    client._jwt = MOCK_TOKEN
    h = client._gateway_headers()
    assert "X-Gizwits-Api-Key" in h


# ── Provision (legacy) ────────────────────────────────────────────────────────

async def test_provision_success(legacy_client, session):
    session.request = MagicMock(return_value=_make_response(200, {}))
    await legacy_client.provision()


async def test_provision_failure_nonfatal(legacy_client, session):
    session.request = MagicMock(return_value=_make_response(400, {"error": "bad"}))
    await legacy_client.provision()


# ── Authenticate ──────────────────────────────────────────────────────────────

async def test_authenticate_aep_success(client, session):
    session.request = MagicMock(return_value=_make_response(200, MOCK_AEP_LOGIN))
    await client.authenticate()
    assert client.api_mode == API_MODE_AEP
    assert client._jwt == MOCK_TOKEN
    assert client.refresh_token == "refresh-abc"


async def test_authenticate_fallback_legacy(client, session):
    """AEP login fails → legacy login succeeds."""

    def _side_effect(method, url, **kwargs):
        if "login/pwd" in url:
            return _make_response(200, {"code": 1000033, "message": "bad"})
        if "/app/login" in url:
            return _make_response(200, {"token": MOCK_TOKEN, "uid": "uid123"})
        return _make_response(200, {})

    session.request = MagicMock(side_effect=_side_effect)
    await client.authenticate()
    assert client.api_mode == API_MODE_LEGACY
    assert client._token == MOCK_TOKEN


async def test_authenticate_aep_bad_credentials(client, session):
    session.request = MagicMock(
        return_value=_make_response(200, {"code": 1000033, "message": "wrong"})
    )

    def _legacy_fail(method, url, **kwargs):
        if "/app/login" in url:
            return _make_response(200, {"error_code": 9004})
        return _make_response(200, {})

    session.request = MagicMock(side_effect=_legacy_fail)
    with pytest.raises(AquaMedicAuthError):
        await client.authenticate()


async def test_authenticate_network_error(client, session):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(side_effect=aiohttp.ClientError("down"))
    cm.__aexit__ = AsyncMock(return_value=False)
    session.request = MagicMock(return_value=cm)
    with pytest.raises(AquaMedicConnectionError):
        await client.authenticate()


async def test_authenticate_restores_stored_session(client, session):
    """Valid JWT + refresh token in config → bindings probe, no password login."""
    client._jwt = MOCK_TOKEN
    client._refresh_token = "refresh-abc"
    client._token_created_at = int(time.time()) - 100
    client._token_expired_at = int(time.time()) + 3600
    session.request = MagicMock(
        return_value=_make_response(200, {"code": 200, "data": {"devices": []}})
    )
    await client.authenticate()
    assert client.api_mode == API_MODE_AEP
    assert "login/pwd" not in str(session.request.call_args_list)


async def test_aep_request_retries_after_refresh(client, session):
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    client._refresh_token = "refresh-abc"
    calls = {"n": 0}

    def _side_effect(method, url, **kwargs):
        calls["n"] += 1
        if "refresh_token" in url:
            return _make_response(
                200,
                {
                    "code": 200,
                    "data": {
                        "token": "new-jwt",
                        "refresh_token": "refresh-abc",
                        "created_at": int(time.time()),
                        "expired_at": int(time.time()) + 3600,
                    },
                },
            )
        if calls["n"] == 1:
            return _make_response(200, {"code": 526, "message": "token expired"})
        return _make_response(200, {"devices": [{"did": MOCK_DID}]})

    session.request = MagicMock(side_effect=_side_effect)
    devices = await client.get_devices()
    assert devices == [{"did": MOCK_DID}]
    assert client._jwt == "new-jwt"


# ── get_devices ───────────────────────────────────────────────────────────────

async def test_get_devices_aep(client, session):
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    devices = [{"did": MOCK_DID, "is_online": True}]
    session.request = MagicMock(
        return_value=_make_response(200, {"devices": devices})
    )
    result = await client.get_devices()
    assert result == devices


async def test_get_devices_legacy(legacy_client, session):
    devices = [{"did": MOCK_DID, "is_online": True}]
    session.request = MagicMock(
        return_value=_make_response(200, {"devices": devices})
    )
    result = await legacy_client.get_devices()
    assert result == devices


async def test_get_devices_http_error(legacy_client, session):
    session.request = MagicMock(return_value=_make_response(500, {"error": "server"}))
    with pytest.raises(AquaMedicConnectionError):
        await legacy_client.get_devices()


# ── get_device_data ───────────────────────────────────────────────────────────

async def test_get_device_data_aep(client, session):
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    payload = {"attr": {"Flow": 80}, "updated_at": 123}
    session.request = MagicMock(return_value=_make_response(200, payload))
    result = await client.get_device_data(MOCK_DID)
    assert result["attr"]["Flow"] == 80


async def test_get_device_data_legacy(legacy_client, session):
    payload = {"attr": {"Flow": 80}, "updated_at": 123}
    session.request = MagicMock(return_value=_make_response(200, payload))
    result = await legacy_client.get_device_data(MOCK_DID)
    assert result["attr"]["Flow"] == 80


async def test_get_device_data_gateway_query_fallback(client, session):
    """Empty AEP devdata → Gateway query supplies attrs."""
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    client._refresh_token = "refresh-abc"

    def _side_effect(method, url, **kwargs):
        if "devdata" in url:
            return _make_response(200, {"data": {}})
        if "devices-manager" in url:
            return _make_response(
                200, {"data": {"attrs": {"Flow": 42}, "updated_at": 99}}
            )
        return _make_response(200, {})

    session.request = MagicMock(side_effect=_side_effect)
    result = await client.get_device_data(MOCK_DID)
    assert result["attr"]["Flow"] == 42


# ── control_device ────────────────────────────────────────────────────────────

async def test_control_device_gateway(client, session):
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    session.request = MagicMock(return_value=_make_response(200, {}))
    await client.control_device(MOCK_DID, {"SwitchON": 1})
    call_args = session.request.call_args
    assert "devices-controller" in call_args[0][1]


async def test_control_device_aep_fallback(client, session):
    """Gateway POST fails → AEP control path."""
    client._api_mode = API_MODE_AEP
    client._jwt = MOCK_TOKEN
    client._refresh_token = "refresh-abc"
    calls: list[str] = []

    def _side_effect(method, url, **kwargs):
        calls.append(url)
        if "devices-controller" in url:
            raise AquaMedicConnectionError("gateway down")
        return _make_response(200, {"code": 200})

    session.request = MagicMock(side_effect=_side_effect)
    await client.control_device(MOCK_DID, {"SwitchON": 1})
    assert any("devices-controller" in u for u in calls)
    assert any("/app/control/" in u for u in calls)


async def test_control_device_legacy(legacy_client, session):
    session.request = MagicMock(return_value=_make_response(200, {}))
    await legacy_client.control_device(MOCK_DID, {"SwitchON": 1})


async def test_control_device_error(legacy_client, session):
    session.request = MagicMock(return_value=_make_response(400, {"error": "bad"}))
    with pytest.raises(AquaMedicAuthError):
        await legacy_client.control_device(MOCK_DID, {"SwitchON": 1})


# ── Normalization ─────────────────────────────────────────────────────────────

def test_normalize_bindings_aep_envelope(client):
    raw = {"code": 200, "data": {"devices": [{"did": "x"}]}}
    data = client._parse_aep_envelope(raw)
    assert client._normalize_bindings(data) == [{"did": "x"}]


def test_normalize_devdata_nested():
    raw = {"data": {"attr": {"Flow": 50}}}
    assert AquaMedicClient._normalize_devdata(raw)["attr"]["Flow"] == 50


# ── get_datapoints ────────────────────────────────────────────────────────────

async def test_get_datapoints(legacy_client, session):
    payload = {"entities": [{"attrs": [{"name": "SwitchON"}]}]}
    session.request = MagicMock(return_value=_make_response(200, payload))
    result = await legacy_client.get_datapoints("some-product-key")
    assert "entities" in result


async def test_get_invalid_json(legacy_client, session):
    resp = MagicMock()
    resp.status = 200
    resp.text = AsyncMock(return_value="not-json{{{{")
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    session.request = MagicMock(return_value=cm)
    with pytest.raises(AquaMedicConnectionError):
        await legacy_client.get_devices()
