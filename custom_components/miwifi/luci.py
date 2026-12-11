"""Luci API Client."""

from __future__ import annotations

import asyncio
import hashlib
import json
from .logger import _LOGGER
import random
import time
import urllib.parse
import uuid
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable

from httpx import AsyncClient, ConnectError, HTTPError, Response, TransportError

from .const import (
    CLIENT_ADDRESS,
    CLIENT_LOGIN_TYPE,
    CLIENT_NONCE_TYPE,
    CLIENT_PUBLIC_KEY,
    CLIENT_URL,
    CLIENT_USERNAME,
    DEFAULT_TIMEOUT,
    DIAGNOSTIC_CONTENT,
    DIAGNOSTIC_DATE_TIME,
    DIAGNOSTIC_MESSAGE,
    PROTOCOL_AUTO,
    PROTOCOL_HTTP,
    PROTOCOL_HTTPS,
    DEFAULT_PROTOCOL,
)
from .enum import EncryptionAlgorithm
from .exceptions import LuciAuthenticationError, LuciConnectionError, LuciError, LuciRequestError

API_PATHS = {
    "login": "xqsystem/login",
    "logout": "web/logout",
    "topo_graph": "misystem/topo_graph",
    "init_info": "xqsystem/init_info",
    "status": "misystem/status",
    "new_status": "misystem/newstatus",
    "mode": "xqnetwork/mode",
    "netmode": "xqnetwork/get_netmode",
    "wifi_ap_signal": "xqnetwork/wifiap_signal",
    "wifi_detail_all": "xqnetwork/wifi_detail_all",
    "wifi_diag_detail_all": "xqnetwork/wifi_diag_detail_all",
    "vpn_status": "xqsystem/vpn_status",
    "set_wifi": "xqnetwork/set_wifi",
    "set_guest_wifi": "xqnetwork/set_wifi_without_restart",
    "avaliable_channels": "xqnetwork/avaliable_channels",
    "wan_info": "xqnetwork/wan_info",
    "reboot": "xqsystem/reboot",
    "led": "misystem/led",
    "qos_switch": "misystem/qos_switch",
    "qos_info": "misystem/qos_info",
    "device_list": "misystem/devicelist",
    "client_details": "misystem/device_list",
    "wifi_connect_devices": "xqnetwork/wifi_connect_devices",
    "set_mac_filter": "xqsystem/set_mac_filter",
    "mac_filter_info": "xqnetwork/wifi_macfilter_info",
    "portforward": "xqnetwork/portforward",
    "add_redirect": "xqnetwork/add_redirect",
    "add_range_redirect": "xqnetwork/add_range_redirect",
    "redirect_apply": "xqnetwork/redirect_apply",
    "delete_redirect": "xqnetwork/delete_redirect",
    "macbind_info": "xqnetwork/macbind_info",
    "lan_dhcp": "xqnetwork/lan_dhcp",
    "mac_bind": "xqnetwork/mac_bind",
    "mac_unbind": "xqnetwork/mac_unbind",
    "rom_update": "xqsystem/check_rom_update",
    "rom_upgrade": "xqsystem/upgrade_rom",
    "flash_permission": "xqsystem/flash_permission",
    
    # --- CB0401V2 / 5G CPE (Magenta/Telekom & variants) ---
    
    "cpe_newstatus": "xqdtcustom/newstatus",
    "cpe_detect": "xqdtcustom/cpe_detect",
    "mobile_net_info": "xqdtcustom/get_mobile_net_info",
    "msgbox_count": "xqmobile/get_msgbox_count",
    
    # -----------------------------------------------
}


# pylint: disable=too-many-public-methods,too-many-arguments
class LuciClient:
    """Luci API Client."""

    ip: str = CLIENT_ADDRESS  # pylint: disable=invalid-name

    _client: AsyncClient
    _password: str | None = None
    _encryption: str = EncryptionAlgorithm.SHA1
    _timeout: int = DEFAULT_TIMEOUT

    _token: str | None = None
    _url: str | None
    _api_paths: dict[str, str]

    def __init__(
        self,
        client: AsyncClient,
        ip: str = CLIENT_ADDRESS,  # pylint: disable=invalid-name
        password: str | None = None,
        encryption: str = EncryptionAlgorithm.SHA1,
        timeout: int = DEFAULT_TIMEOUT,
        protocol: str = DEFAULT_PROTOCOL,
        client_factory: Callable[[], AsyncClient] | None = None,
    ) -> None:
        """Initialize API client.

        :param client: AsyncClient: AsyncClient object
        :param ip: str: device ip address
        :param password: str: device password
        :param encryption: str: password encryption algorithm
        :param timeout: int: Query execution timeout
        :param protocol: str: Connection protocol (auto, http, https)
        """

        ip = ip.removesuffix("/")

        self._client = client
        self.ip = ip  # pylint: disable=invalid-name
        self._password = password
        self._encryption = encryption
        self._timeout = timeout
        self._protocol = protocol
        self._detected_protocol = None
        self._login_lock = asyncio.Lock()
        self._client_factory = client_factory

        # URL será configurada dinámicamente
        self._url = None

        self.diagnostics: dict[str, Any] = {}
        self.authentication_failed = False
        self._api_paths = API_PATHS.copy()
        self._mode_retry_at = 0.0
        self._mode_fallback_logged = False
        
    async def _request_with_retry(self, method: str, url: str, **kwargs) -> Response:
        """Execute GET/POST on self._client.

        If the client is closed, recreate it once and retry.
        (Idea taken from pacorola commit, adapted to HA shared client usage.)
        """
        try:
            func = getattr(self._client, method)
            return await func(url, **kwargs)
        except RuntimeError as e:
            msg = str(e).lower()
            if "client has been closed" in msg or "closed" in msg:
                # Close defensively (if half-open) then recreate using factory if available
                try:
                    await self._client.aclose()
                except Exception:
                    pass

                if self._client_factory is not None:
                    self._client = self._client_factory()
                else:
                    # Fallback (kept as last resort)
                    self._client = AsyncClient()

                func = getattr(self._client, method)
                return await func(url, **kwargs)
            raise

    async def _detect_protocol(self) -> str:
        """Detect the correct protocol for the router.
        
        :return str: detected protocol (http or https)
        """
        if self._detected_protocol is not None:
            return self._detected_protocol
            
        if self._protocol != PROTOCOL_AUTO:
            self._detected_protocol = self._protocol
            return self._detected_protocol
            
        # Try HTTPS first (more secure)
        protocols_to_try = [PROTOCOL_HTTPS, PROTOCOL_HTTP]
        
        for protocol in protocols_to_try:
            test_url = CLIENT_URL.format(protocol=protocol, ip=self.ip)
            try:
                
                response = await self._request_with_retry("get", f"{test_url}/", timeout=5)
                if response.status_code < 500:  # Any response except server error
                    self._detected_protocol = protocol
                    return protocol
            except Exception:
                continue
                
        # Default to HTTP if both fail
        self._detected_protocol = PROTOCOL_HTTP
        return PROTOCOL_HTTP
    
    def _get_url(self, protocol: str = None) -> str:
        """Get the base URL with the specified or detected protocol.
        
        :param protocol: str: Protocol to use (optional)
        :return str: Base URL
        """
        if protocol is None:
            protocol = self._detected_protocol or PROTOCOL_HTTP
        return CLIENT_URL.format(protocol=protocol, ip=self.ip)

    async def login(self) -> dict:
        """Login method

        :return dict: dict with login data.
        """

        # Detect protocol if not done yet
        protocol = await self._detect_protocol()
        self._url = self._get_url(protocol)

        _method: str = self._api_paths["login"]
        _nonce: str = self.generate_nonce()
        _url: str = f"{self._url}/api/{_method}"

        _request_data: dict = {
            "username": CLIENT_USERNAME,
            "logtype": str(CLIENT_LOGIN_TYPE),
            "password": self.generate_password_hash(_nonce, str(self._password)),
            "nonce": _nonce,
        }

        try:
            self._debug("Start request", _url, json.dumps(_request_data), _method, True)

            response: Response = await self._request_with_retry(
                "post",
                _url,
                data=_request_data,
                timeout=self._timeout,
            )


            if response.status_code in (401, 403):
                self._token = None
                self.authentication_failed = True
                raise LuciAuthenticationError("Router rejected the login credentials")

            self._debug("Successful request", _url, response.content, _method)

            _data: dict = json.loads(response.content)
        except (HTTPError, ConnectError, TransportError, ValueError, TypeError) as _e:
            self._debug("Connection error", _url, _e, _method)

            raise LuciConnectionError("Connection error") from _e

        if _data.get("code") in (401, "401"):
            self._token = None
            self.authentication_failed = True
            raise LuciAuthenticationError("Router rejected the login credentials")

        if response.status_code != 200 or "token" not in _data:
            self._debug("Failed to get token", _url, _data, _method)

            raise LuciRequestError("Failed to get token")

        self.authentication_failed = False
        self._token = _data["token"]

        return _data

    async def logout(self) -> None:
        """Logout method"""

        if self._token is None:
            return

        # Ensure we have a URL configured
        if self._url is None and self._detected_protocol:
            self._url = self._get_url()

        if self._url is None:
            return

        _method: str = self._api_paths["logout"]
        _url: str = f"{self._url}/;stok={self._token}/{_method}"

        try:
            response: Response = await self._request_with_retry("get", _url, timeout=self._timeout)
            self._debug("Successful request", _url, response.content, _method)
            
        except (HTTPError, ConnectError, TransportError, ValueError, TypeError) as _e:
            self._debug("Logout error", _url, _e, _method)

    async def get(
        self,
        path: str,
        query_params: dict | None = None,
        use_stok: bool = True,
        errors: dict[int, str] | None = None,
        timeout: float | None = None,
    ) -> dict:
        """GET method.

        :param path: str: api method
        :param query_params: dict | None: Data
        :param use_stok: bool: is use stack
        :param errors: dict[int, str] | None: errors list
        :return dict: dict with api data.
        """

        if self.authentication_failed:
            raise LuciAuthenticationError("Router rejected the login credentials")

        if use_stok and self._token is None:
            raise LuciRequestError("Token not found")

        if query_params is not None and len(query_params) > 0:
            path += f"?{urllib.parse.urlencode(query_params, doseq=True)}"

        # Ensure we have a URL configured
        if self._url is None and self._detected_protocol:
            self._url = self._get_url()
            
        if self._url is None:
            raise LuciRequestError("No URL configured - protocol detection may have failed")

        _stok: str = f";stok={self._token}/" if use_stok else ""
        _url: str = f"{self._url}/{_stok}api/{path}"

        try:
            _call_timeout = self._timeout if timeout is None else timeout
            response: Response = await self._request_with_retry("get", _url, timeout=_call_timeout)


            self._debug("Successful request", _url, response.content, path)

            _data: dict = json.loads(response.content)
        except (
            HTTPError,
            ConnectError,
            TransportError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ) as _e:
            self._debug("Connection error", _url, _e, path)

            raise LuciConnectionError("Connection error") from _e

        if "code" not in _data or _data["code"] > 0:
            _code: int = -1 if "code" not in _data else int(_data["code"])
            self._debug("Invalid error code received", _url, _data, path)

            # Si el router devuelve invalid token, hacemos re-login y reintentamos 1 vez
            msg = str(_data.get("msg", "")).lower()
            if use_stok and ("invalid token" in msg):
                _LOGGER.debug("[MiWiFi] Invalid token detected on GET %s -> re-login and retry once", path.split("?", 1)[0])

                async with self._login_lock:
                    # otro refresh pudo haber relogueado ya; si aun falla, login de nuevo
                    await self.login()

                # Reintento único (sin recursión infinita)
                _stok = f";stok={self._token}/" if use_stok else ""
                _url = f"{self._url}/{_stok}api/{path}"

                _call_timeout = self._timeout if timeout is None else timeout
                response = await self._request_with_retry("get", _url, timeout=_call_timeout)
                _data = json.loads(response.content)

                # si vuelve a fallar, caeremos al raise de abajo
                if "code" in _data and int(_data.get("code", 1)) == 0:
                    return _data

                # recalculamos para el raise final
                _code = -1 if "code" not in _data else int(_data["code"])
                msg = str(_data.get("msg", "")).lower()

            if "code" in _data and errors is not None and _data["code"] in errors:
                raise LuciError(errors[_data["code"]])

            raise LuciRequestError(
                _data.get("msg", f"Invalid error code received: {_code}"), response=_data
            )

        return _data

    async def topo_graph(self) -> dict:
        """misystem/topo_graph method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["topo_graph"], use_stok=False)

    async def init_info(self) -> dict:
        """xqsystem/init_info method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["init_info"])

    async def status(self) -> dict:
        """misystem/status method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["status"])
    
    async def misystem_info(self) -> dict:
        """Devuelve la info global misystem (dev, wan, mem, etc.)."""

        try:
            data = await self.status()
            if isinstance(data, dict) and "dev" in data:
                return data
        except Exception as e:
            self._debug(
                "misystem_info status() failed",
                self._url or "",
                e,
                "misystem_info",
            )

        try:
            return await self.get("misystem/")
        except Exception as e:
            self._debug(
                "misystem_info misystem/ failed",
                self._url or "",
                e,
                "misystem_info",
            )
            return {}


    async def new_status(self) -> dict:
        """misystem/newstatus method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["new_status"])
    
    # ---------------- CB0401V2 / 5G CPE endpoints ----------------
    async def cpe_newstatus(self, timeout: float | None = None) -> dict:
        """xqdtcustom/newstatus (CB0401V2) - device/mobile status payload."""
        return await self.get(self._api_paths["cpe_newstatus"], timeout=timeout)

    async def cpe_detect(self, timeout: float | None = None) -> dict:
        """xqdtcustom/cpe_detect (CB0401V2) - SIM/registration/network summary."""
        return await self.get(self._api_paths["cpe_detect"], timeout=timeout)

    async def get_mobile_net_info(self, timeout: float | None = None) -> dict:
        """xqdtcustom/get_mobile_net_info (CB0401V2) - signal + data usage + ipv4info."""
        return await self.get(self._api_paths["mobile_net_info"], timeout=timeout)

    async def msgbox_count(self, timeout: float | None = None) -> dict:
        """xqmobile/get_msgbox_count (CB0401V2) - SMS counter."""
        return await self.get(self._api_paths["msgbox_count"], timeout=timeout)
    
    # ------------------------------------------------------------

    async def mode(self) -> dict:
        """Use a working fallback, periodically retrying the primary endpoint."""
        now = time.monotonic()
        tried_primary = now >= self._mode_retry_at
        if tried_primary:
            try:
                response = await self.get(self._api_paths["mode"])
                self._mode_retry_at = 0.0
                return response
            except (LuciError, Exception) as err:
                # LuciError currently inherits BaseException; cancellation must
                # still propagate during shutdown and integration reloads.
                log = _LOGGER.debug if self._mode_fallback_logged else _LOGGER.info
                log(
                    "[%s] Endpoint %s failed; trying %s: %s",
                    self.ip, self._api_paths["mode"], self._api_paths["netmode"], err,
                )
                self._mode_fallback_logged = True

        try:
            response = await self.netmode()
            if isinstance(response, dict) and "netmode" in response and "mode" not in response:
                response = {**response, "mode": response["netmode"]}
            if tried_primary:
                # Do not permanently classify transient/authentication failures
                # as unsupported. Re-probe after five minutes or on reload.
                self._mode_retry_at = now + 300
            return response
        except (LuciError, Exception) as err:
            self._mode_retry_at = 0.0
            _LOGGER.error("[%s] Fallback endpoint %s also failed: %s", self.ip, self._api_paths["netmode"], err)
            return {"mode": 0}

    async def netmode(self) -> dict:
        """Compatibilidad con self_check: alias de xqnetwork/mode.

        :return dict: dict con la información del modo de red.
        """
        return await self.get(self._api_paths["netmode"])

    async def wifi_ap_signal(self) -> dict:
        """xqnetwork/wifiap_signal method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["wifi_ap_signal"])

    async def wifi_detail_all(self) -> dict:
        """xqnetwork/wifi_detail_all method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["wifi_detail_all"])

    async def wifi_diag_detail_all(self) -> dict:
        """xqnetwork/wifi_diag_detail_all method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["wifi_diag_detail_all"])

    async def vpn_status(self) -> dict:
        """xqsystem/vpn_status method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["vpn_status"])

    async def set_wifi(self, data: dict) -> dict:
        """xqnetwork/set_wifi method.

        :param data: dict: Adapter data
        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["set_wifi"], data)

    async def set_guest_wifi(self, data: dict) -> dict:
        """xqnetwork/set_wifi_without_restart method.

        :param data: dict: Adapter data
        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["set_guest_wifi"], data)

    async def avaliable_channels(self, index: int = 1) -> dict:
        """xqnetwork/avaliable_channels method.

        :param index: int: Index wifi adapter
        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["avaliable_channels"], {"wifiIndex": index})

    async def wan_info(self, wan_name: str | None = None) -> dict:
        """xqnetwork/wan_info method.

        :return dict: dict with api data.
        """

        if wan_name is not None:
            return await self.get(self._api_paths["wan_info"], {"wan_name": wan_name})
        return await self.get(self._api_paths["wan_info"])

    async def multiwan_info(self) -> dict:
        """Read the multi-WAN service configuration; never change its policy."""
        return await self.get("misystem/get_ps_service", {"service": "multiwan"})

    async def reboot(self) -> dict:
        """xqsystem/reboot method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["reboot"])

    async def led(self, state: int | None = None) -> dict:
        """misystem/led method.

        :param state: int|None: on/off state
        :return dict: dict with api data.
        """

        data: dict = {}
        if state is not None:
            data["on"] = state

        return await self.get(self._api_paths["led"], data)

    async def qos_toggle(self, qosState: int = 0) -> dict:
        """misystem/qos_switch method.

        :param qosState: int: 0 or 1 to toggle the QOS feature
        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["qos_switch"], {"on": qosState})


    async def qos_info(self) -> dict:
        """misystem/qos_info method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["qos_info"])

    async def device_list(self) -> dict:
        """misystem/devicelist method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["device_list"])

    async def client_details(self) -> dict:
        """Read extended client metrics; not a replacement for the client census."""
        try:
            return await self.get(self._api_paths["client_details"], timeout=5.0)
        except LuciConnectionError as _e:
            # get() also reports an answer that is not JSON as a connection error.
            # A firmware without this route answers HTTP 404 with a page: the
            # router was reached, and asking again in a minute will not help.
            if isinstance(_e.__cause__, ValueError):
                raise LuciRequestError("Client details not available") from _e
            raise

    async def wifi_connect_devices(self) -> dict:
        """xqnetwork/wifi_connect_devices method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["wifi_connect_devices"])
    
    async def set_mac_filter(self, mac: str, allow: bool) -> dict:
            """xqsystem/set_mac_filter method.

            Allows you to block or unblock internet access for a device.
            allow=True -> WAN allowed (unblocked)
            allow=False -> WAN blocked

            :param mac: str: MAC address
            :param allow: bool: Permission status
            :return dict: dict with API data.
            """
            data = {"mac": mac, "wan": "1" if allow else "0"}
            return await self.get(self._api_paths["set_mac_filter"], data)

    async def macfilter_info(self, timeout: float | None = None) -> dict:
        """xqnetwork/wifi_macfilter_info method.

        Returns the current state of the filtered MAC list.

        :return dict: dict with API data.
        """
        short_timeout = 6 if timeout is None else timeout

        try:
            return await self.get(self._api_paths["mac_filter_info"], timeout=short_timeout)
        except LuciConnectionError:
            
            if timeout is not None:
                raise

            return await self.get(self._api_paths["mac_filter_info"], timeout=8)


    async def check_mac_filter_support(self) -> bool:
        """Check if the router supports set_mac_filter API."""
        try:
            await self.set_mac_filter("00:00:00:00:00:00", True)
            return True
        except Exception:
            return False
        
    
    async def portforward(self, ftype: int = 1) -> dict:
        """Get port forwarding rules (ftype 1 = single port, 2 = range)."""
        _LOGGER.debug("Requesting NAT rules with ftype=%s", ftype)
        try:
            data = await self.get(self._api_paths["portforward"], {"ftype": ftype})
            _LOGGER.debug("NAT response received for ftype=%s", ftype)
            return data

        except LuciRequestError as e:
            # ✅ Si es token inválido, que suba (para que el updater aplique cooldown/gestión)
            if "invalid token" in str(e).lower():
                raise
            _LOGGER.warning("[MiWiFi] Failed to retrieve NAT rules for ftype=%s: %s", ftype, type(e).__name__)
            return {}

        except Exception as e:
            _LOGGER.warning("[MiWiFi] Failed to retrieve NAT rules for ftype=%s: %s", ftype, type(e).__name__)
            return {}

            
    async def add_redirect(self, name: str, proto: int, sport: int, ip: str, dport: int) -> dict:
        """Add a single port forwarding rule."""
        # Ensure we have a URL configured
        if self._url is None and self._detected_protocol:
            self._url = self._get_url()
        if self._url is None:
            raise LuciRequestError("No URL configured - protocol detection may have failed")
            
        _url = f"{self._url}/;stok={self._token}/api/{self._api_paths['add_redirect']}"
        data = {
            "name": name,
            "proto": proto,
            "sport": sport,
            "ip": ip,
            "dport": dport,
        }
        response = await self._request_with_retry("post", _url, data=data, timeout=self._timeout)
        _data = json.loads(response.content)
        if response.status_code != 200 or _data.get("code", 1) != 0:
            raise LuciRequestError(f"Failed to add rule: {_data}")
        return _data

    async def add_range_redirect(self, name: str, proto: int, fport: int, tport: int, ip: str) -> dict:
        """Add a port range forwarding rule."""
        # Ensure we have a URL configured
        if self._url is None and self._detected_protocol:
            self._url = self._get_url()
        if self._url is None:
            raise LuciRequestError("No URL configured - protocol detection may have failed")
            
        _url = f"{self._url}/;stok={self._token}/api/{self._api_paths['add_range_redirect']}"
        data = {
            "name": name,
            "proto": proto,
            "fport": fport,
            "tport": tport,
            "ip": ip,
        }
        response = await self._request_with_retry("post", _url, data=data, timeout=self._timeout)
        _data = json.loads(response.content)
        if response.status_code != 200 or _data.get("code", 1) != 0:
            raise LuciRequestError(f"Failed to add port range: {_data}")
        return _data

    async def redirect_apply(self) -> dict:
        """Apply NAT rule changes after adding/deleting."""
        return await self.get(self._api_paths["redirect_apply"])

    async def delete_redirect(self, port: int, proto: int) -> dict:
        """Delete a port forwarding rule."""
        # Ensure we have a URL configured
        if self._url is None and self._detected_protocol:
            self._url = self._get_url()
        if self._url is None:
            raise LuciRequestError("No URL configured - protocol detection may have failed")
            
        _url = f"{self._url}/;stok={self._token}/api/{self._api_paths['delete_redirect']}"
        data = {"port": port, "proto": proto}
        response = await self._request_with_retry("post", _url, data=data, timeout=self._timeout)
        _data = json.loads(response.content)
        if response.status_code != 200 or _data.get("code", 1) != 0:
            raise LuciRequestError(f"Failed to delete rule: {_data}")
        return _data


    async def dhcp_bindings(self) -> dict:
        """Read static DHCP bindings and the router's candidate clients on demand."""
        return await self.get(self._api_paths["macbind_info"])

    async def dhcp_settings(self) -> dict:
        """Read LAN DHCP configuration without modifying the pool."""
        return await self.get(self._api_paths["lan_dhcp"])

    async def _dhcp_post(self, endpoint: str, data: dict) -> dict:
        """Send one mutation once; never retry an ambiguous write or log its data."""
        if not self._url or not self._token:
            raise LuciRequestError("DHCP authentication unavailable")
        url = f"{self._url}/;stok={self._token}/api/{self._api_paths[endpoint]}"
        # A timed-out write may already have taken effect. In particular, do not
        # route this through _request_with_retry or retry after authentication.
        response = await self._client.post(url, data=data, timeout=self._timeout)
        result = response.json()
        if response.status_code != 200 or not isinstance(result, dict) or result.get("code") != 0:
            raise LuciRequestError("Router rejected DHCP operation")
        return result

    async def dhcp_bind(self, binding: dict) -> dict:
        """Incremental single-MAC upsert on a verified firmware profile."""
        return await self._dhcp_post("mac_bind", {"data": json.dumps([binding], ensure_ascii=False)})

    async def dhcp_unbind(self, mac: str) -> dict:
        """Remove only the selected MAC; no bulk or guessed API fallbacks."""
        return await self._dhcp_post("mac_unbind", {"mac": mac})

    async def rom_update(self) -> dict:
        """xqsystem/check_rom_update method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["rom_update"])

    async def rom_upgrade(self, data: dict) -> dict:
        """xqsystem/upgrade_rom method.

        :param data: dict: Rom data
        :return dict: dict with api data.
        """

        return await self.get(
            self._api_paths["rom_upgrade"],
            data,
            errors={
                6: "Download failed",
                7: "No disk space",
                8: "Download failed",
                9: "Upgrade package verification failed",
                10: "Failed to flash",
            },
        )

    async def flash_permission(self) -> dict:
        """xqsystem/flash_permission method.

        :return dict: dict with api data.
        """

        return await self.get(self._api_paths["flash_permission"])

    def sha(self, key: str) -> str:
        """Generate sha by key.

        :param key: str: the key from which to get the hash
        :return str: sha from key.
        """

        if self._encryption == EncryptionAlgorithm.SHA256:
            return hashlib.sha256(key.encode()).hexdigest()

        return hashlib.sha1(key.encode()).hexdigest()

    @staticmethod
    def get_mac_address() -> str:
        """Generate fake mac address.

        :return str: mac address.
        """

        as_hex: str = f"{uuid.getnode():012x}"

        return ":".join(as_hex[i : i + 2] for i in range(0, 12, 2))

    def generate_nonce(self) -> str:
        """Generate fake nonce.

        :return str: nonce.
        """

        rand: str = f"{int(time.time())}_{int(random.random() * 1000)}"

        return f"{CLIENT_NONCE_TYPE}_{self.get_mac_address()}_{rand}"

    def generate_password_hash(self, nonce: str, password: str) -> str:
        """Generate the firmware's login challenge response.

        Xiaomi's login page requires H(nonce + H(password + public_key)),
        where H is SHA-1 or SHA-256 according to the firmware. This is a wire
        protocol requirement, not a password-storage KDF. Replacing H with
        Argon2, bcrypt or PBKDF2 would prevent authentication. The fast hashes
        still permit offline guessing of a captured login exchange; see
        https://github.com/JuanManuelRomeroGarcia/hass-miwifi/wiki/Authentication-security for the limitation and mitigations.

        :param nonce: str: nonce
        :param password: str: password
        :return str: sha from password and nonce.
        """

        return self.sha(nonce + self.sha(password + CLIENT_PUBLIC_KEY))

    def _debug(
        self, message: str, url: str, content: Any, path: str, is_only_log: bool = False
    ) -> None:
        """Debug log

        :param message: str: Message
        :param url: str: URL
        :param content: Any: Content
        :param path: str: Path
        :param is_only_log: bool: Is only log
        """

        #_LOGGER.debug("%s (%s): %s", message, url, str(content))

        if is_only_log:
            return

        if isinstance(content, BaseException):
            _content = type(content).__name__
        elif isinstance(content, (dict, list)):
            _content = deepcopy(content)
        else:
            try:
                _content = json.loads(content)
            except (ValueError, TypeError):
                _content = {"body_omitted": "non_json"}

            if not isinstance(_content, (dict, list)):
                _content = {"body_omitted": "non_json"}

        # Query strings may contain Wi-Fi passwords. Never retain them as keys.
        path = path.split("?", 1)[0]
        self.diagnostics[path] = {
            DIAGNOSTIC_DATE_TIME: datetime.now().replace(microsecond=0).isoformat(),
            DIAGNOSTIC_MESSAGE: message,
            DIAGNOSTIC_CONTENT: _content,
        }
