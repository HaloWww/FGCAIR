from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Awaitable, Callable

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - Home Assistant should provide paho via mqtt deps or custom install.
    mqtt = None  # type: ignore[assignment]

from .const import API_BASE, API_HOST, APP_ID, INDOOR_MESH_PREFIX, SITE_HOST

_LOGGER = logging.getLogger(__name__)
_MQTT_CLIENT_ID_ALPHABET = (
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


class FGCAirError(Exception):
    """FGCAir 云端请求错误。"""


class FGCAirAuthError(FGCAirError):
    """FGCAir token 或账号认证错误。"""


WsMessageCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class FGCAirSession:
    uid: str
    token: str
    expire_at: int | None = None


def _is_token_expired_error(text: str) -> bool:
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    if isinstance(data, dict):
        if str(data.get("error_code")) in {"9004", "9006"}:
            return True
        data = data.get("error_message") or data.get("message")
    return isinstance(data, str) and data.strip().lower() in {
        "token expired",
        "token invalid",
    }


def _response_error(status: int, raw: str, *, login: bool) -> FGCAirError:
    # Do not include the body, request URL, device ID or login details in errors.
    if status == 401 or (status in (400, 403) and _is_token_expired_error(raw)):
        return FGCAirAuthError("云端拒绝认证")
    if login and status in (400, 403):
        return FGCAirAuthError("登录请求被拒绝")
    return FGCAirError(f"云端请求失败 (HTTP {status})")


def _request_sync(
    method: str,
    path: str,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    host: str | None = API_HOST,
    app_id: str = APP_ID,
    timeout: int = 20,
) -> Any:
    login = path == "/app/login"
    if query:
        path = f"{path}?{urllib.parse.urlencode(query)}"
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "GizWifiSDK (v21.23030112)",
        "X-Gizwits-Application-Id": app_id,
        "language": "zh-CN",
    }
    if host:
        headers["Host"] = host
    if token:
        headers["X-Gizwits-User-token"] = token
    req = urllib.request.Request(
        f"{API_BASE}{path}", data=data, headers=headers, method=method
    )
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read().decode("utf-8", errors="replace")
            raise _response_error(exc.code, detail, login=login) from None
        payload = json.loads(raw) if raw else None
    except (OSError, HTTPException) as exc:
        raise FGCAirError(f"云端连接失败 ({type(exc).__name__})") from None
    except (ValueError, RecursionError):
        raise FGCAirError("云端返回的数据不是有效 JSON") from None
    if isinstance(payload, dict) and payload.get("error_code") not in (
        None,
        "",
        0,
        "0",
    ):
        if login:
            raise FGCAirAuthError("登录请求被拒绝")
        if _is_token_expired_error(raw):
            raise FGCAirAuthError("云端令牌失效")
        raise FGCAirError("云端返回业务错误")
    _LOGGER.debug("FGCAir %s response status=%s", method, status)
    return payload


class FGCAirClient:
    """FGCAir 私有云 HTTP 客户端。"""

    def __init__(
        self, username: str, password: str, session: FGCAirSession | None = None
    ) -> None:
        self.username = username
        self.password = password
        self.session = session
        self.on_session_refresh: Callable[[FGCAirSession], None] | None = None
        self._login_task: asyncio.Task[FGCAirSession] | None = None
        self._device_locks: dict[str, asyncio.Lock] = {}
        self._sequence_owners: dict[str, asyncio.Task[Any] | None] = {}
        self._ws_subscribed_dids: set[str] = set()
        self._ws_message_callback: WsMessageCallback | None = None
        self._mqtt_task: asyncio.Task[None] | None = None
        self._mqtt_stop = asyncio.Event()
        self._mqtt_client: Any | None = None
        self._mqtt_loop: asyncio.AbstractEventLoop | None = None
        self._mqtt_devices: list[dict[str, Any]] = []
        self._mqtt_cached_devices: list[dict[str, Any]] = []
        self._mqtt_update_interval = 60

    async def _request(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(_request_sync, *args, **kwargs)

    async def login(self) -> FGCAirSession:
        if self._login_task is None or self._login_task.done():
            self._login_task = asyncio.create_task(self._login(), name="fgcair_login")
        # Cancelling one request must not cancel the login other commands rely on.
        return await asyncio.shield(self._login_task)

    async def _login(self) -> FGCAirSession:
        payloads = [
            {"username": self.username, "password": self.password, "lang": "zh-cn"},
            {"phone": self.username, "password": self.password, "lang": "zh-cn"},
        ]
        for payload in payloads:
            try:
                data = await self._request("POST", "/app/login", body=payload)
            except FGCAirAuthError:
                # Some accounts must use 'phone'. Do not retry a network failure.
                continue
            if not isinstance(data, dict):
                raise FGCAirError("登录返回的数据格式不正确")
            uid = data.get("uid") or data.get("user_id")
            token = data.get("token")
            if not uid or not token:
                raise FGCAirError("登录响应缺少用户或令牌字段")
            self.session = FGCAirSession(str(uid), str(token), data.get("expire_at"))
            if self.on_session_refresh is not None:
                self.on_session_refresh(self.session)
            return self.session
        raise FGCAirAuthError("登录失败，请检查账号或密码")

    async def ensure_session(self, force: bool = False) -> FGCAirSession:
        if self._login_task is not None and not self._login_task.done():
            return await asyncio.shield(self._login_task)
        if force or not self.session or not self.session.token:
            return await self.login()
        return self.session

    async def list_bindings(self, refresh: bool = True) -> list[dict[str, Any]]:
        if refresh:
            await self.ensure_session()
        if not self.session:
            raise FGCAirAuthError("尚未登录")
        data = await self._request(
            "GET",
            "/app/bindings",
            token=self.session.token,
            query={"show_disabled": 0, "limit": 200, "skip": 0},
        )
        if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
            raise FGCAirError("设备列表返回的数据格式不正确")
        return [device for device in data["devices"] if isinstance(device, dict)]

    def set_ws_message_callback(self, callback: WsMessageCallback) -> None:
        self._ws_message_callback = callback

    async def start_ws_listener(
        self,
        dids: list[str],
        update_interval: int = 60,
        cached_devices: list[dict[str, Any]] | None = None,
    ) -> None:
        await self.start_mqtt_listener(dids, update_interval, cached_devices)

    async def stop_ws_listener(self) -> None:
        await self.stop_mqtt_listener()

    async def start_mqtt_listener(
        self,
        dids: list[str],
        update_interval: int = 60,
        cached_devices: list[dict[str, Any]] | None = None,
    ) -> None:
        self._ws_subscribed_dids = set(dids)
        self._mqtt_update_interval = max(10, int(update_interval))
        self._mqtt_cached_devices = cached_devices or []
        if self._mqtt_task and not self._mqtt_task.done():
            return
        self._mqtt_loop = asyncio.get_running_loop()
        self._mqtt_stop.clear()
        self._mqtt_task = asyncio.create_task(
            self._mqtt_loop_task(), name="fgcair_mqtt_listener"
        )

    async def stop_mqtt_listener(self) -> None:
        self._mqtt_stop.set()
        if self._mqtt_client is not None:
            await asyncio.to_thread(_mqtt_disconnect, self._mqtt_client)
            self._mqtt_client = None
        task = self._mqtt_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._mqtt_task = None

    async def _mqtt_loop_task(self) -> None:
        if mqtt is None:
            _LOGGER.warning("FGCAir MQTT disabled because paho-mqtt is not installed")
            return
        backoff = 1
        rejected: FGCAirSession | None = None
        while not self._mqtt_stop.is_set():
            session = self.session
            try:
                # Refresh inside the retry boundary. A temporary login failure must
                # not kill the listener. A parallel control may already have refreshed.
                session = await self.ensure_session(
                    force=rejected is not None and rejected is session
                )
                rejected = None
                bindings = self._mqtt_cached_devices or await self.list_bindings(
                    refresh=False
                )
                selected = self._ws_subscribed_dids
                devices = [
                    device for device in bindings if str(device.get("did")) in selected
                ]
                if not devices:
                    devices = [
                        device
                        for device in bindings
                        if indoor_index(device) is not None
                    ]
                gateway = _gateway_device_for(devices, bindings)
                if not gateway:
                    raise FGCAirError("找不到 MQTT 网关设备")
                self._mqtt_devices = devices
                await self._mqtt_session(gateway, devices)
                backoff = 1
                continue
            except asyncio.CancelledError:
                raise
            except FGCAirAuthError:
                rejected = session
                _LOGGER.warning(
                    "FGCAir MQTT authentication failed, retrying in %ss", backoff
                )
            except Exception as exc:
                _LOGGER.warning(
                    "FGCAir MQTT error (%s), retrying in %ss",
                    type(exc).__name__,
                    backoff,
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _mqtt_session(
        self, gateway: dict[str, Any], devices: list[dict[str, Any]]
    ) -> None:
        assert self.session
        host = str(gateway.get("host") or "m2m.fgcawx.com")
        port = int(gateway.get("port_s") or 8883)
        gateway_did = str(gateway.get("did"))
        client_id = _mqtt_client_id(self.session.uid)
        client = await asyncio.to_thread(
            _build_mqtt_client,
            client_id,
            self.session.uid,
            self.session.token,
            self._handle_mqtt_message,
        )
        self._mqtt_client = client
        _LOGGER.debug("FGCAir MQTT connecting")
        disconnected = await asyncio.to_thread(
            _mqtt_connect, client, host, port, gateway_did, client_id
        )
        try:
            while not self._mqtt_stop.is_set():
                if disconnected.is_set() or not client.is_connected():
                    raise FGCAirError("MQTT 连接已断开，准备重连")
                for device in devices:
                    payload = _mqtt_query_payload(device)
                    if payload:
                        result = client.publish(
                            f"app2dev/{gateway_did}/{client_id}", payload, qos=0
                        )
                        if result.rc != mqtt.MQTT_ERR_SUCCESS:
                            raise FGCAirError(f"MQTT 发布失败 rc={result.rc}")
                        await asyncio.sleep(0.35)
                for _ in range(self._mqtt_update_interval):
                    if self._mqtt_stop.is_set():
                        break
                    if disconnected.is_set() or not client.is_connected():
                        raise FGCAirError("MQTT 连接已断开，准备重连")
                    await asyncio.sleep(1)
        finally:
            await asyncio.to_thread(_mqtt_disconnect, client)
            if self._mqtt_client is client:
                self._mqtt_client = None

    def _handle_mqtt_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        attrs_by_mesh = _parse_mqtt_state_payload(message.payload)
        if not attrs_by_mesh or not self._ws_message_callback or not self._mqtt_loop:
            return
        mesh_to_device = {
            str(device.get("mesh_id") or device.get("mac")): device
            for device in self._mqtt_devices
            if device.get("mesh_id") or device.get("mac")
        }
        for mesh_id, attrs in attrs_by_mesh.items():
            device = mesh_to_device.get(mesh_id)
            if not device or not device.get("did"):
                continue
            callback = self._ws_message_callback(str(device["did"]), attrs)
            future = asyncio.run_coroutine_threadsafe(callback, self._mqtt_loop)
            future.add_done_callback(_log_mqtt_callback_error)

    async def datapoint(self, product_key: str) -> dict[str, Any] | None:
        try:
            return await self._request(
                "GET",
                "/v2/datapoint",
                query={"product_key": product_key, "format": "json"},
                host=SITE_HOST,
            )
        except FGCAirError:
            return None

    async def control(self, did: str, attrs: dict[str, Any]) -> Any:
        if (
            did in self._sequence_owners
            and self._sequence_owners[did] is asyncio.current_task()
        ):
            return await self._send_control(did, attrs)
        async with self._device_locks.setdefault(did, asyncio.Lock()):
            return await self._send_control(did, attrs)

    async def _send_control(self, did: str, attrs: dict[str, Any]) -> Any:
        session = await self.ensure_session()
        path = f"/app/control/{did}"
        try:
            return await self._request(
                "POST", path, token=session.token, body={"attrs": attrs}
            )
        except FGCAirAuthError:
            # Retry only a rejected token, once. A timeout may mean a write succeeded.
            session = await self.ensure_session(force=self.session is session)
            return await self._request(
                "POST", path, token=session.token, body={"attrs": attrs}
            )

    async def control_sequence(
        self, did: str, attrs: dict[str, Any], delay: float = 0.35
    ) -> list[Any]:
        results = []
        async with self._device_locks.setdefault(did, asyncio.Lock()):
            self._sequence_owners[did] = asyncio.current_task()
            try:
                for key, value in attrs.items():
                    results.append(await self.control(did, {key: value}))
                    await asyncio.sleep(delay)
            finally:
                self._sequence_owners.pop(did, None)
        return results

    async def latest(self, did: str) -> dict[str, Any]:
        await self.ensure_session()
        if not self.session:
            raise FGCAirAuthError("尚未登录")
        return await self._request(
            "GET", f"/app/devdata/{did}/latest", token=self.session.token
        )


def _log_mqtt_callback_error(future: Any) -> None:
    try:
        future.result()
    except (
        Exception
    ) as exc:  # pragma: no cover - defensive logging for background MQTT callbacks.
        _LOGGER.warning("FGCAir MQTT state callback failed (%s)", type(exc).__name__)


def _mqtt_client_id(uid: str) -> str:
    cleaned = "".join(ch for ch in uid if ch in _MQTT_CLIENT_ID_ALPHABET)
    if (
        cleaned
        and all(ch in "0123456789abcdefABCDEF" for ch in cleaned)
        and len(cleaned) >= 16
    ):
        value = int(cleaned, 16)
        suffix = ""
        while value:
            value, index = divmod(value, len(_MQTT_CLIENT_ID_ALPHABET))
            suffix = _MQTT_CLIENT_ID_ALPHABET[index] + suffix
        cleaned = suffix or "0"
    return f"usr{cleaned[-20:].rjust(20, '0')}"


def _build_mqtt_client(
    client_id: str, uid: str, token: str, on_message: Callable[[Any, Any, Any], None]
) -> Any:
    if mqtt is None:
        raise FGCAirError("paho-mqtt 未安装")
    client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv31)
    client.username_pw_set(f"2${APP_ID}${uid}", token)
    client.tls_set(cert_reqs=ssl.CERT_NONE)
    client.tls_insecure_set(True)
    client.on_message = on_message
    return client


def _mqtt_connect(
    client: Any, host: str, port: int, gateway_did: str, client_id: str
) -> threading.Event:
    connected = threading.Event()
    disconnected = threading.Event()
    error: dict[str, int] = {}

    def on_connect(_client: Any, _userdata: Any, _flags: Any, rc: int) -> None:
        if rc != 0:
            error["rc"] = rc
        connected.set()

    def on_disconnect(_client: Any, _userdata: Any, _rc: int, *_extra: Any) -> None:
        disconnected.set()

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.connect(host, port, keepalive=15)
    client.loop_start()
    if not connected.wait(20):
        _mqtt_disconnect(client)
        raise FGCAirError("MQTT 连接超时")
    if error:
        _mqtt_disconnect(client)
        if error["rc"] in (4, 5):
            raise FGCAirAuthError(f"MQTT 认证失败 rc={error['rc']}")
        raise FGCAirError(f"MQTT 连接失败 rc={error['rc']}")
    client.subscribe(f"ser2cli_res/{client_id}/#", qos=0)
    client.subscribe(f"dev2app/{gateway_did}", qos=0)
    client.subscribe(f"dev2app/{gateway_did}/{client_id}", qos=0)
    return disconnected


def _mqtt_disconnect(client: Any) -> None:
    try:
        client.disconnect()
    finally:
        client.loop_stop()


def _gateway_device_for(
    devices: list[dict[str, Any]], bindings: list[dict[str, Any]]
) -> dict[str, Any] | None:
    gw_dids = {str(device.get("gw_did")) for device in devices if device.get("gw_did")}
    for device in bindings:
        if str(device.get("did")) in gw_dids:
            return device
    for device in bindings:
        if device.get("type") == "gateway":
            return device
    for device in devices:
        if device.get("gw_did"):
            return {
                "did": device.get("gw_did"),
                "host": device.get("host"),
                "port_s": device.get("port_s"),
                "type": "gateway",
            }
    return None


def _mqtt_query_payload(device: dict[str, Any]) -> bytes | None:
    mesh_id = str(device.get("mesh_id") or device.get("mac") or "")
    if not mesh_id:
        return None
    return (
        bytes.fromhex("00 00 00 03 20 00 00 90 72 00 01 12")
        + mesh_id.encode("ascii")
        + bytes.fromhex("00 05 12 ff ff ff ff")
    )


def _parse_mqtt_state_payload(payload: bytes) -> dict[str, dict[str, Any]]:
    if len(payload) < 33 or payload[:4] != b"\x00\x00\x00\x03":
        return {}
    if payload[4] == 0x28:
        return _parse_mqtt_short_payload(payload)
    if payload[4:6] != b"\xad\x01":
        return {}
    mesh_len = payload[12]
    mesh_start = 13
    mesh_end = mesh_start + mesh_len
    if mesh_len <= 0 or len(payload) < mesh_end + 31:
        return {}
    try:
        mesh_id = payload[mesh_start:mesh_end].decode("ascii")
    except UnicodeDecodeError:
        return {}
    body = payload[mesh_end:]
    attrs: dict[str, Any] = {}
    mode_flags = body[8]
    power = body[9]
    room_temp = body[12]
    target_temp = body[10] / 2 if 32 <= body[10] <= 60 else None
    mode = _mqtt_mode_from_flags(mode_flags)
    speed = body[7] * 2 + (1 if mode_flags & 0x80 else 0)
    if mode is not None:
        attrs["Mode_indoor_PK4"] = mode
    if 0 <= speed <= 6:
        attrs["Speed_indoor_PK4"] = speed
    attrs["Power_indoor_PK4"] = bool(power & 0x01)
    if target_temp is not None:
        attrs["Temp_indoor_PK4"] = target_temp
    if room_temp:
        attrs["Roomtemp_indoor_PK4"] = room_temp
    if not attrs:
        return {}
    return {mesh_id: attrs}


def _parse_mqtt_short_payload(payload: bytes) -> dict[str, dict[str, Any]]:
    if len(payload) < 38 or payload[11] != 0x12:
        return {}
    try:
        mesh_id = payload[12:30].decode("ascii")
    except UnicodeDecodeError:
        return {}
    selector = payload[35]
    value = payload[37]
    attrs: dict[str, Any] = {}
    if selector == 0x08:
        mode = _mqtt_mode_from_code(value)
        if mode is not None:
            attrs["Mode_indoor_PK4"] = mode
    elif selector == 0x10 and 0 <= value <= 6:
        attrs["Speed_indoor_PK4"] = value
    return {mesh_id: attrs} if attrs else {}


def _mqtt_mode_from_flags(mode_flags: int) -> int | None:
    return _mqtt_mode_from_code((mode_flags & 0x70) >> 4)


def _mqtt_mode_from_code(mode_code: int) -> int | None:
    return mode_code if mode_code in (1, 2, 4) else None


def indoor_index(device: dict[str, Any]) -> int | None:
    mesh_id = str(device.get("mesh_id") or device.get("mac") or "")
    if len(mesh_id) >= 6 and mesh_id[-6:-2] == INDOOR_MESH_PREFIX:
        try:
            return int(mesh_id[-2:], 16) + 1
        except ValueError:
            return None
    return None


def indoor_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [device for device in devices if _is_indoor_device(device)]


def _is_indoor_device(device: dict[str, Any]) -> bool:
    if indoor_index(device) is not None:
        return True
    product_name = str(device.get("product_name") or "")
    return "室内机" in product_name


def state_attrs_from_cache(cache: dict[str, Any], did: str) -> dict[str, Any]:
    entry = cache.get(did, {}) if isinstance(cache, dict) else {}
    attrs = entry.get("attrs", {}) if isinstance(entry, dict) else {}
    return attrs if isinstance(attrs, dict) else {}


def merge_state_cache(
    cache: dict[str, Any],
    device: dict[str, Any],
    attrs: dict[str, Any],
    *,
    reported: bool = True,
) -> dict[str, Any]:
    did = str(device.get("did") or "")
    entry = cache.get(did, {}) if isinstance(cache.get(did), dict) else {}
    old_attrs = entry.get("attrs", {}) if isinstance(entry.get("attrs"), dict) else {}
    cache[did] = {
        **entry,
        "did": did,
        "mac": device.get("mac") or entry.get("mac"),
        "index": indoor_index(device) or entry.get("index"),
        "attrs": {**old_attrs, **attrs},
    }
    if reported:
        cache[did]["updated_at"] = int(time.time())
    return cache
