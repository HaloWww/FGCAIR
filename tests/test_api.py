"""Exercise HTTP, MQTT recovery and state caching without any real connections."""

import asyncio
import logging
import unittest
from io import BytesIO, StringIO
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

if __package__:
    from .offline import api
else:
    from offline import api


DEVICE = {"did": "unit", "gw_did": "hub", "mesh_id": "000000000000040001"}


def response(body):
    wrapper = MagicMock()
    wrapper.__enter__.return_value.read.return_value = body
    wrapper.__enter__.return_value.status = 200
    return wrapper


def http_error(code, body=b""):
    return HTTPError("http://example.invalid", code, "mock", {}, BytesIO(body))


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = api.FGCAirClient(
            "dummy-id", "dummy-pwd", api.FGCAirSession("demo", "dummy-token")
        )
        self.opener = self.enterContext(patch.object(api.urllib.request, "urlopen"))
        self.opener.side_effect = AssertionError("Unexpected HTTP request")

    def test_state_reports_preserve_temperature_selection(self):
        cache = {"unit": {"attrs": {"x": 1}, "temp_source_entity_id": "sensor.temp"}}
        api.merge_state_cache(cache, DEVICE, {"y": 2})
        self.assertEqual(cache["unit"]["attrs"], {"x": 1, "y": 2})
        self.assertEqual(cache["unit"]["temp_source_entity_id"], "sensor.temp")

    def test_optimistic_writes_do_not_count_as_reports(self):
        cache = {}
        api.merge_state_cache(cache, DEVICE, {"x": 1}, reported=False)
        self.assertNotIn("updated_at", cache["unit"])
        cache["unit"]["updated_at"] = 123
        api.merge_state_cache(cache, DEVICE, {"x": 2}, reported=False)
        self.assertEqual(cache["unit"]["updated_at"], 123)
        api.merge_state_cache(cache, DEVICE, {"x": 2})
        self.assertGreater(cache["unit"]["updated_at"], 123)

    async def test_temporary_login_failure_does_not_kill_listener(self):
        client = self.client
        client._mqtt_cached_devices = [DEVICE]
        client._ws_subscribed_dids = {"unit"}
        attempts = []

        async def session(gateway, devices):
            attempts.append(gateway["did"])
            if len(attempts) == 1:
                raise api.FGCAirAuthError("temporary auth rejection")
            client._mqtt_stop.set()

        client._mqtt_session = session
        client._request = AsyncMock(
            side_effect=[
                api.FGCAirError("temporary outage"),
                {"uid": "demo", "token": "fresh"},
            ]
        )
        real_sleep = asyncio.sleep

        async def no_delay(delay):
            # Yield so that wait_for still terminates a broken retry loop.
            await real_sleep(0)

        with (
            patch.object(api, "mqtt", MagicMock()),
            patch.object(api.asyncio, "sleep", no_delay),
            self.assertLogs(api._LOGGER, level="WARNING"),
        ):
            await asyncio.wait_for(client._mqtt_loop_task(), timeout=2)
        self.assertEqual(attempts, ["hub", "hub"])
        self.assertEqual(client.session.token, "fresh")

    def test_request_logs_omit_sensitive_data(self):
        stream = StringIO()
        logger = logging.Logger("offline", level=logging.DEBUG)
        logger.addHandler(logging.StreamHandler(stream))
        self.opener.side_effect = [response(b'{"uid":"demo","token":"dummy-token"}')]
        with patch.object(api, "_LOGGER", logger):
            api._request_sync(
                "POST",
                "/app/login",
                body={"username": "dummy-id", "password": "dummy-pwd"},
            )
        for value in ("dummy-id", "dummy-pwd", "dummy-token"):
            self.assertNotIn(value, stream.getvalue())

    async def test_login_distinguishes_bad_response_from_rejected_credentials(self):
        for result in [
            URLError("offline"),
            TimeoutError(),
            response(b"not JSON"),
            response(b"{}"),
        ]:
            with self.subTest(result=type(result).__name__):
                self.opener.reset_mock()
                self.opener.side_effect = [result]
                with self.assertRaises(api.FGCAirError) as error:
                    await self.client.login()
                self.assertNotIsInstance(error.exception, api.FGCAirAuthError)
                self.opener.assert_called_once()
        self.opener.side_effect = [http_error(400), http_error(401)]
        with self.assertRaises(api.FGCAirAuthError):
            await self.client.login()

    async def test_same_device_commands_are_serial(self):
        order = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def request(method, path, *, token, body):
            (key,) = body["attrs"]
            order.append(key)
            if key == "power":
                started.set()
                await release.wait()

        self.client._request = request
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            tasks.create_task(
                self.client.control_sequence(
                    "unit", {"power": True, "heat": True}, delay=0
                )
            )
            await started.wait()
            tasks.create_task(self.client.control("unit", {"off": True}))
            tasks.create_task(self.client.control_sequence("unit", {"fan": 2}, delay=0))
            await asyncio.sleep(0)
            await self.client.control("other", {"other": True})
            release.set()
        self.assertEqual(order, ["power", "other", "heat", "off", "fan"])

    async def test_concurrent_refresh_uses_one_login_and_callback(self):
        callback = Mock()
        self.client.on_session_refresh = callback
        tokens = []

        async def request(method, path, **kwargs):
            await asyncio.sleep(0)
            if path == "/app/login":
                return {"token": "fresh", "uid": "demo"}
            tokens.append(kwargs["token"])
            if kwargs["token"] == "dummy-token":
                raise api.FGCAirAuthError("expired")
            return {}

        self.client._request = request
        await asyncio.gather(
            self.client.control("unit", {"power": True}),
            self.client.control("other", {"power": True}),
        )
        callback.assert_called_once_with(self.client.session)
        self.assertCountEqual(tokens, ["dummy-token", "dummy-token", "fresh", "fresh"])

    async def test_cloud_error_does_not_report_success(self):
        self.opener.side_effect = [
            response(b'{"error_code": 98765, "error_message": "mock failure"}')
        ]
        with self.assertRaises(api.FGCAirError):
            await self.client.control("unit", {"power": True})
        self.opener.assert_called_once()

    async def test_no_replay_on_uncertain_or_forbidden_writes(self):
        for result in [
            TimeoutError(),
            URLError("offline"),
            response(b"bad JSON"),
            http_error(403, b'{"message": "forbidden"}'),
            http_error(429),
            http_error(503),
        ]:
            with self.subTest(result=type(result).__name__):
                self.opener.reset_mock()
                self.opener.side_effect = [result]
                with self.assertRaises(api.FGCAirError) as error:
                    await self.client.control("unit", {"power": True})
                self.assertNotIsInstance(error.exception, api.FGCAirAuthError)
                self.opener.assert_called_once()

    async def test_token_rejection_allows_only_one_retry(self):
        for result in [
            http_error(401),
            http_error(403, b'{"error_code": "9006"}'),
            response(b'{"error_code": 9004}'),
        ]:
            with self.subTest(result=type(result).__name__):
                self.opener.reset_mock()
                self.opener.side_effect = [
                    result,
                    response(b'{"uid":"demo","token":"new-token"}'),
                    http_error(401),
                ]
                with self.assertRaises(api.FGCAirAuthError):
                    await self.client.control("unit", {"power": True})
                paths = [call.args[0].selector for call in self.opener.call_args_list]
                self.assertEqual(
                    paths, ["/app/control/unit", "/app/login", "/app/control/unit"]
                )


if __name__ == "__main__":
    unittest.main()
