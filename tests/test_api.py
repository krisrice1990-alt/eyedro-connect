"""Tests for /getdata parsing and the single-GET client."""

import asyncio
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

api = load("api")


class TestParseGetdata(unittest.TestCase):
    def test_documented_two_channel_example(self):
        readings = api.parse_getdata(
            {"data": [[988, 11665, 11800, 1360], [989, 11665, 4854, 560]]}
        )
        self.assertEqual(len(readings), 2)
        self.assertAlmostEqual(readings[0].power_factor, 0.988)
        self.assertAlmostEqual(readings[0].voltage_v, 116.65)
        self.assertAlmostEqual(readings[0].current_a, 11.8)
        self.assertEqual(readings[0].power_w, 1360.0)
        self.assertEqual(readings[1].power_w, 560.0)

    def test_single_channel(self):
        readings = api.parse_getdata({"data": [[1000, 12000, 1000, 120]]})
        self.assertEqual(len(readings), 1)
        self.assertAlmostEqual(readings[0].power_factor, 1.0)

    def test_four_channels(self):
        row = [990, 23000, 5000, 1138]
        readings = api.parse_getdata({"data": [row, row, row, row]})
        self.assertEqual(len(readings), 4)
        self.assertAlmostEqual(readings[3].voltage_v, 230.0)

    def test_legacy_five_field_row_ignores_reserved_field(self):
        readings = api.parse_getdata({"data": [[988, 11665, 11800, 1360, 0]]})
        self.assertEqual(readings[0].power_w, 1360.0)

    def test_negative_watts_mean_export(self):
        readings = api.parse_getdata({"data": [[950, 24000, 10000, -2280]]})
        self.assertEqual(readings[0].power_w, -2280.0)

    def test_zero_watts(self):
        readings = api.parse_getdata({"data": [[0, 11665, 0, 0]]})
        self.assertEqual(readings[0].power_w, 0.0)

    def test_malformed_payloads_rejected(self):
        bad_payloads = [
            None,
            [],
            "data",
            {},
            {"data": None},
            {"data": []},
            {"data": "nope"},
            {"data": [[988, 11665, 11800]]},  # too few fields
            {"data": [[988, 11665, 11800, 1360, 0, 0]]},  # too many
            {"data": [["988", 11665, 11800, 1360]]},  # string field
            {"data": [[True, 11665, 11800, 1360]]},  # bool is not a reading
            {"data": [[float("nan"), 11665, 11800, 1360]]},
            {"data": [[float("inf"), 11665, 11800, 1360]]},
            {"data": [[988, 11665, 11800, 1360]] * 17},  # absurd row count
        ]
        for payload in bad_payloads:
            with self.subTest(payload=repr(payload)):
                with self.assertRaises(api.EyedroInvalidResponseError):
                    api.parse_getdata(payload)


class _FakeResponse:
    def __init__(self, status=200, payload=None, json_error=False):
        self.status = status
        self._payload = payload
        self._json_error = json_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class _FakeSession:
    """Records every GET so tests can prove exactly one request is made."""

    def __init__(self, response=None, error=None):
        self._response = response
        self._error = error
        self.urls = []

    def get(self, url):
        self.urls.append(url)
        if self._error is not None:
            raise self._error
        return self._response


class TestClient(unittest.TestCase):
    def fetch(self, session, host="192.0.2.10", port=80):
        client = api.EyedroClient(session, host, port, timeout=5)
        return asyncio.run(client.async_fetch())

    def test_fetch_success_single_get(self):
        session = _FakeSession(
            _FakeResponse(payload={"data": [[988, 11665, 11800, 1360]]})
        )
        readings = self.fetch(session)
        self.assertEqual(readings[0].power_w, 1360.0)
        self.assertEqual(session.urls, ["http://192.0.2.10:80/getdata"])

    def test_fetch_uses_given_port(self):
        session = _FakeSession(_FakeResponse(payload={"data": [[1, 1, 1, 1]]}))
        self.fetch(session, port=8080)
        self.assertEqual(session.urls, ["http://192.0.2.10:8080/getdata"])

    def test_http_error_is_connection_error(self):
        session = _FakeSession(_FakeResponse(status=500))
        with self.assertRaises(api.EyedroConnectionError):
            self.fetch(session)

    def test_timeout_is_connection_error(self):
        session = _FakeSession(error=TimeoutError())
        with self.assertRaises(api.EyedroConnectionError):
            self.fetch(session)

    def test_unreachable_is_connection_error(self):
        session = _FakeSession(error=OSError("no route to host"))
        with self.assertRaises(api.EyedroConnectionError):
            self.fetch(session)

    def test_non_json_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(json_error=True))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)

    def test_wrong_shape_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(payload={"hello": "world"}))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)


if __name__ == "__main__":
    unittest.main()
