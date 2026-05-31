"""Async Gizwits API client for Aqua Medic devices (AEP + Gateway, legacy fallback)."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import aiohttp

from .const import (
    AEP_PATH_BINDINGS,
    AEP_PATH_CONTROL,
    AEP_PATH_DEVDATA,
    AEP_PATH_LOGIN_PWD,
    AEP_PATH_REFRESH_TOKEN,
    GATEWAY_PATH_DEVICE_CONTROL,
    GATEWAY_PATH_DEVICE_QUERY,
    GIZWITS_API_URLS,
    GIZWITS_APP_KEY,
    GIZWITS_GATEWAY_API_KEY,
    GIZWITS_LEGACY_APP_ID,
    GIZWITS_REGION_ENDPOINTS,
    GIZWITS_USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

API_MODE_AEP = "aep"
API_MODE_LEGACY = "legacy"

# AEP error codes that should trigger token refresh or legacy fallback.
_AEP_AUTH_CODES = frozenset({505, 526, 1000033})


def _sim_urls(host: str) -> dict[str, str]:
    """Build legacy Open API URL map for the local simulator."""
    h = host.rstrip("/")
    return {
        "LOGIN": f"{h}/app/login",
        "PROVISION": f"{h}/app/provision",
        "BINDINGS": f"{h}/app/bindings",
        "DEVDATA": f"{h}/app/devdata/{{device_id}}/latest",
        "CONTROL": f"{h}/app/control/{{device_id}}",
        "DATAPOINT": f"{h}/app/datapoint",
    }


class AquaMedicAuthError(Exception):
    """Raised when authentication fails."""


class AquaMedicConnectionError(Exception):
    """Raised when the API cannot be reached."""


class AquaMedicClient:
    """Async client: AEP login + Gateway control (primary), Open API (fallback)."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        region: str = "eu",
        sim_host: str | None = None,
        lang: str = "en",
        access_token: str | None = None,
        refresh_token: str | None = None,
        token_created_at: int | None = None,
        token_expired_at: int | None = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._region = region
        self._lang = lang.split("-")[0] if lang else "en"

        if region == "sim" and sim_host:
            host = sim_host.rstrip("/")
            self._aep_base = host
            self._gateway_base = host
            self._legacy_urls = _sim_urls(host)
        elif region in GIZWITS_REGION_ENDPOINTS:
            endpoints = GIZWITS_REGION_ENDPOINTS[region]
            self._aep_base = endpoints["aep_base"]
            self._gateway_base = endpoints["gateway_base"]
            self._legacy_urls = GIZWITS_API_URLS[region]
        else:
            raise ValueError(f"Unknown region: {region}")

        self._api_mode: str = API_MODE_AEP
        self._jwt: str | None = access_token
        self._refresh_token: str | None = refresh_token
        self._uid: str | None = None
        self._token_created_at: int | None = token_created_at
        self._token_expired_at: int | None = token_expired_at
        # Legacy Open API user token
        self._token: str | None = None

    @property
    def api_mode(self) -> str:
        """Return active API stack: ``aep`` or ``legacy``."""
        return self._api_mode

    @property
    def access_token(self) -> str | None:
        """Current JWT for AEP/Gateway (for config entry persistence)."""
        return self._jwt

    @property
    def refresh_token(self) -> str | None:
        """Refresh token from last AEP login (for config entry persistence)."""
        return self._refresh_token

    @property
    def token_expired_at(self) -> int | None:
        """JWT expiry timestamp (Unix seconds)."""
        return self._token_expired_at

    @property
    def token_created_at(self) -> int | None:
        """JWT creation timestamp (Unix seconds)."""
        return self._token_created_at

    # ── URL builders ──────────────────────────────────────────────────────────

    def _aep_url(self, path: str) -> str:
        return f"{self._aep_base.rstrip('/')}{path}"

    def _gateway_url(self, path: str) -> str:
        return f"{self._gateway_base.rstrip('/')}{path}"

    # ── Request wrappers ──────────────────────────────────────────────────────

    def _wrap_aep(self, data: dict[str, Any]) -> dict[str, Any]:
        return {"appKey": GIZWITS_APP_KEY, "data": data, "version": "1.0"}

    def _aep_headers(self) -> dict[str, str]:
        h: dict[str, str] = {
            "Content-Type": "application/json",
            "Version": "1.0",
            "X-Gizwits-Application-Id": GIZWITS_APP_KEY,
            "User-Agent": GIZWITS_USER_AGENT,
        }
        if self._jwt:
            h["Authorization"] = self._jwt
        return h

    def _gateway_headers(self) -> dict[str, str]:
        h = self._aep_headers()
        h["X-Gizwits-Api-Key"] = GIZWITS_GATEWAY_API_KEY
        return h

    def _legacy_headers(self, authenticated: bool = False) -> dict[str, str]:
        h: dict[str, str] = {
            "X-Gizwits-Application-Id": GIZWITS_LEGACY_APP_ID,
            "Content-Type": "application/json",
            "User-Agent": GIZWITS_USER_AGENT,
        }
        if authenticated and self._token:
            h["X-Gizwits-User-token"] = self._token
        return h

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict | None = None,
        params: dict | None = None,
        auth_error: type[Exception] = AquaMedicConnectionError,
    ) -> dict:
        try:
            async with self._session.request(
                method,
                url,
                json=json_body,
                params=params,
                headers=headers,
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError as exc:
                    raise AquaMedicConnectionError(
                        f"Invalid JSON from {url}: {text[:200]}"
                    ) from exc
                if resp.status >= 400:
                    raise auth_error(f"HTTP {resp.status} from {url}: {data}")
                return data
        except aiohttp.ClientError as exc:
            raise AquaMedicConnectionError(str(exc)) from exc

    def _parse_aep_envelope(self, body: dict) -> dict[str, Any]:
        """Extract inner ``data`` from AEP response; raise on error codes."""
        code = body.get("code")
        if code is not None and code != 200:
            if code in _AEP_AUTH_CODES:
                raise AquaMedicAuthError(f"AEP error {code}: {body.get('message', body)}")
            raise AquaMedicConnectionError(f"AEP error {code}: {body.get('message', body)}")
        inner = body.get("data")
        if isinstance(inner, dict):
            return inner
        if inner is not None:
            return {"data": inner}
        return body

    # ── Token lifecycle ─────────────────────────────────────────────────────────

    async def ensure_valid_token(self) -> None:
        """Refresh JWT when past half lifetime (AEP mode only)."""
        if self._api_mode != API_MODE_AEP or not self._jwt:
            return
        if not self._token_expired_at or not self._token_created_at:
            return
        now = int(time.time())
        lifetime = self._token_expired_at - self._token_created_at
        if lifetime <= 0:
            return
        if now < self._token_created_at + lifetime // 2:
            return
        if not self._refresh_token:
            return
        try:
            await self._refresh_aep_token()
        except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
            _LOGGER.warning("Token refresh failed, re-login: %s", exc)
            await self._authenticate_aep()

    def _store_aep_tokens(self, data: dict[str, Any]) -> None:
        jwt_block = data.get("jwtAuthenticationDto") or {}
        token = jwt_block.get("token") or data.get("token")
        if not token:
            raise AquaMedicAuthError(f"No JWT in AEP login response: {data}")
        self._jwt = token
        self._uid = data.get("uid")
        self._refresh_token = data.get("refreshToken") or data.get("refresh_token")
        self._token_created_at = data.get("createdAt") or data.get("created_at")
        self._token_expired_at = data.get("expiredAt") or data.get("expired_at")
        if not self._token_created_at:
            self._token_created_at = int(time.time())
        if not self._token_expired_at:
            self._token_expired_at = self._token_created_at + 86400

    async def _refresh_aep_token(self) -> None:
        if not self._refresh_token:
            raise AquaMedicAuthError("No refresh token available")
        if not self._jwt:
            raise AquaMedicAuthError("No JWT for refresh request")
        body = await self._request_json(
            "POST",
            self._aep_url(AEP_PATH_REFRESH_TOKEN),
            headers=self._aep_headers(),
            json_body=self._wrap_aep(
                {
                    "clientId": GIZWITS_APP_KEY,
                    "refresh": True,
                    "refresh_token": self._refresh_token,
                }
            ),
            auth_error=AquaMedicAuthError,
        )
        data = self._parse_aep_envelope(body)
        token = data.get("token")
        if not token:
            raise AquaMedicAuthError(f"No token in refresh response: {data}")
        self._jwt = token
        self._refresh_token = data.get("refresh_token") or data.get("refreshToken")
        self._token_created_at = data.get("created_at") or data.get("createdAt")
        self._token_expired_at = data.get("expired_at") or data.get("expiredAt")
        _LOGGER.debug("AEP token refreshed.")

    async def _authenticate_aep(self) -> None:
        _LOGGER.debug("AEP login for %s on %s…", self._username, self._aep_base)
        body = await self._request_json(
            "POST",
            self._aep_url(AEP_PATH_LOGIN_PWD),
            headers={
                "Content-Type": "application/json",
                "X-Gizwits-Application-Id": GIZWITS_APP_KEY,
                "User-Agent": GIZWITS_USER_AGENT,
            },
            json_body=self._wrap_aep(
                {
                    "account": self._username,
                    "password": self._password,
                    "lang": self._lang,
                    "refreshToken": True,
                }
            ),
            auth_error=AquaMedicAuthError,
        )
        data = self._parse_aep_envelope(body)
        self._store_aep_tokens(data)
        _LOGGER.info("AEP authentication successful (region=%s).", self._region)

    async def _switch_to_legacy(self) -> None:
        _LOGGER.info(
            "Falling back to legacy Open API (region=%s).", self._region
        )
        await self._authenticate_legacy()
        self._api_mode = API_MODE_LEGACY

    # ── Legacy Open API ─────────────────────────────────────────────────────────

    async def _post_legacy(
        self,
        url: str,
        payload: dict,
        authenticated: bool = False,
    ) -> dict:
        return await self._request_json(
            "POST",
            url,
            headers=self._legacy_headers(authenticated),
            json_body=payload,
            auth_error=AquaMedicAuthError,
        )

    async def _get_legacy(self, url: str, params: dict | None = None) -> dict:
        return await self._request_json(
            "GET",
            url,
            headers=self._legacy_headers(authenticated=True),
            params=params,
            auth_error=AquaMedicConnectionError,
        )

    async def provision(self) -> None:
        """Provision a virtual mobile client (legacy only, non-fatal)."""
        phone_id = str(uuid.uuid4()).upper()
        _LOGGER.debug("Provisioning with phone_id %s…", phone_id[:8])
        try:
            await self._post_legacy(
                self._legacy_urls["PROVISION"],
                {
                    "phone_id": phone_id,
                    "os": "Linux",
                    "os_ver": "5.4",
                    "sdk_version": "2.23.23.01613",
                    "phone_model": "Home Assistant",
                },
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Provisioning failed (non-fatal): %s", exc)

    async def _authenticate_legacy(self) -> None:
        await self.provision()
        data = await self._post_legacy(
            self._legacy_urls["LOGIN"],
            {"username": self._username, "password": self._password},
        )
        token = data.get("token")
        if not token:
            raise AquaMedicAuthError(f"No token in legacy login response: {data}")
        self._token = token
        _LOGGER.debug("Legacy authentication successful.")

    async def _aep_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict | None = None,
        params: dict | None = None,
        allow_refresh: bool = True,
    ) -> dict:
        """AEP/Gateway request with one refresh+retry on auth errors."""
        hdrs = headers or self._aep_headers()
        try:
            body = await self._request_json(
                method,
                url,
                headers=hdrs,
                json_body=json_body,
                params=params,
                auth_error=AquaMedicAuthError,
            )
        except AquaMedicAuthError:
            if allow_refresh and self._refresh_token and self._jwt:
                _LOGGER.debug(
                    "AEP HTTP auth error, refreshing token and retrying once."
                )
                await self._refresh_aep_token()
                return await self._aep_request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    params=params,
                    allow_refresh=False,
                )
            raise

        code = body.get("code")
        if code is not None and code != 200:
            if code in _AEP_AUTH_CODES:
                if allow_refresh and self._refresh_token and self._jwt:
                    _LOGGER.debug(
                        "AEP error %s, refreshing token and retrying once.", code
                    )
                    await self._refresh_aep_token()
                    return await self._aep_request(
                        method,
                        url,
                        headers=headers,
                        json_body=json_body,
                        params=params,
                        allow_refresh=False,
                    )
                raise AquaMedicAuthError(
                    f"AEP error {code}: {body.get('message', body)}"
                )
            raise AquaMedicConnectionError(
                f"AEP error {code}: {body.get('message', body)}"
            )
        return body

    async def _probe_aep_session(self) -> None:
        """Verify stored JWT via bindings (no legacy fallback)."""
        await self.ensure_valid_token()
        body = await self._aep_request(
            "GET",
            self._aep_url(AEP_PATH_BINDINGS),
            params={"limit": 1, "skip": 0},
        )
        if "code" in body:
            self._parse_aep_envelope(body)

    async def _get_devices_aep(self) -> list[dict]:
        await self.ensure_valid_token()
        body = await self._aep_request(
            "GET",
            self._aep_url(AEP_PATH_BINDINGS),
            params={"limit": 50, "skip": 0},
        )
        if "code" in body:
            inner = self._parse_aep_envelope(body)
            return self._normalize_bindings(inner)
        return self._normalize_bindings(body)

    async def _get_device_data_aep(self, device_id: str) -> dict:
        await self.ensure_valid_token()
        url = self._aep_url(AEP_PATH_DEVDATA.format(device_id=device_id))
        body = await self._aep_request(
            "GET",
            url,
            params={"show_expected_status": 1},
        )
        if "code" in body:
            inner = self._parse_aep_envelope(body)
            result = self._normalize_devdata(inner)
        else:
            result = self._normalize_devdata(body)
        if result.get("attr"):
            return result
        gw_url = self._gateway_url(
            GATEWAY_PATH_DEVICE_QUERY.format(device_id=device_id)
        )
        gw_body = await self._aep_request(
            "GET",
            gw_url,
            headers=self._gateway_headers(),
        )
        return self._normalize_gateway_query(gw_body)

    async def _control_device_aep(self, device_id: str, attrs: dict) -> None:
        await self.ensure_valid_token()
        gw_url = self._gateway_url(
            GATEWAY_PATH_DEVICE_CONTROL.format(device_id=device_id)
        )
        try:
            await self._aep_request(
                "POST",
                gw_url,
                headers=self._gateway_headers(),
                json_body={"datas": [{"attrs": attrs}]},
            )
            _LOGGER.debug("Gateway control sent to %s: %s", device_id, attrs)
            return
        except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
            _LOGGER.warning(
                "Gateway control failed for %s (%s), trying AEP control.",
                device_id,
                exc,
            )
        await self._aep_request(
            "POST",
            self._aep_url(AEP_PATH_CONTROL.format(device_id=device_id)),
            json_body=self._wrap_aep(attrs),
        )
        _LOGGER.debug("AEP control sent to %s: %s", device_id, attrs)

    # ── Public API ────────────────────────────────────────────────────────────

    async def authenticate(self) -> None:
        """Restore AEP session, login, or fall back to legacy Open API."""
        if (
            self._jwt
            and self._refresh_token
            and self._token_expired_at
            and self._token_expired_at > int(time.time())
        ):
            try:
                self._api_mode = API_MODE_AEP
                await self._probe_aep_session()
                _LOGGER.info(
                    "AEP session restored from config (region=%s).", self._region
                )
                return
            except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
                _LOGGER.debug("Stored AEP session invalid (%s), re-login.", exc)

        try:
            await self._authenticate_aep()
            self._api_mode = API_MODE_AEP
        except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
            _LOGGER.warning("AEP login failed (%s), trying legacy API.", exc)
            await self._switch_to_legacy()

    @staticmethod
    def _normalize_bindings(raw: dict) -> list[dict]:
        if "devices" in raw:
            devices = raw["devices"]
            return devices if isinstance(devices, list) else []
        inner = raw.get("data")
        if isinstance(inner, dict) and "devices" in inner:
            devices = inner["devices"]
            return devices if isinstance(devices, list) else []
        if isinstance(inner, list):
            return inner
        if isinstance(raw, list):
            return raw
        return []

    @staticmethod
    def _normalize_devdata(raw: dict) -> dict:
        if "attr" in raw:
            return raw
        inner = raw.get("data")
        if isinstance(inner, dict):
            if "attr" in inner:
                return inner
            attrs = inner.get("attrs") or inner.get("attributes")
            if attrs is not None:
                return {
                    "attr": attrs,
                    "updated_at": inner.get("updated_at") or inner.get("updatedAt"),
                }
        attrs = raw.get("attrs")
        if attrs is not None:
            return {"attr": attrs, "updated_at": raw.get("updated_at")}
        return raw

    @staticmethod
    def _normalize_gateway_query(raw: dict) -> dict:
        """Map Gateway query response to coordinator ``{attr: …}`` shape."""
        inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        attrs = inner.get("attrs") or inner.get("attr")
        if isinstance(attrs, dict):
            return {"attr": attrs, "updated_at": inner.get("updated_at")}
        return AquaMedicClient._normalize_devdata(raw)

    async def get_devices(self) -> list[dict]:
        """Return all devices bound to the account."""
        if self._api_mode == API_MODE_AEP:
            try:
                return await self._get_devices_aep()
            except AquaMedicAuthError:
                await self._switch_to_legacy()
                return await self.get_devices()
        data = await self._get_legacy(
            self._legacy_urls["BINDINGS"], params={"limit": 50}
        )
        return self._normalize_bindings(data)

    async def get_device_data(self, device_id: str) -> dict:
        """Return the latest reported attribute values for *device_id*."""
        if self._api_mode == API_MODE_AEP:
            try:
                return await self._get_device_data_aep(device_id)
            except AquaMedicAuthError:
                await self._switch_to_legacy()
                return await self.get_device_data(device_id)
        data = await self._get_legacy(
            self._legacy_urls["DEVDATA"].format(device_id=device_id)
        )
        return self._normalize_devdata(data)

    async def get_datapoints(self, product_key: str) -> dict:
        """Return the datapoint schema for a product (legacy Open API)."""
        if self._api_mode == API_MODE_AEP:
            await self._switch_to_legacy()
        return await self._get_legacy(
            self._legacy_urls["DATAPOINT"], params={"product_key": product_key}
        )

    async def control_device(self, device_id: str, attrs: dict) -> None:
        """Send a control command to *device_id*."""
        if self._api_mode == API_MODE_AEP:
            try:
                await self._control_device_aep(device_id, attrs)
                return
            except AquaMedicAuthError:
                await self._switch_to_legacy()
                await self.control_device(device_id, attrs)
                return

        url = self._legacy_urls["CONTROL"].format(device_id=device_id)
        await self._post_legacy(url, {"attrs": attrs}, authenticated=True)
        _LOGGER.debug("Legacy control sent to %s: %s", device_id, attrs)
